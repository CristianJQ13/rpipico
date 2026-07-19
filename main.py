import uasyncio as asyncio
import machine
import ubinascii
import time
import gc

from mqtt_as import MQTTClient
from mqtt_local import config 

# Configuración de pines
MIC_PIN = 26                                                    # GP26 (ADC0) -> Salida OUT del MAX9814
BOTON_PIN = 15                                                  # GP15 -> Pulsador DISPARO (hacia GND)
BOTON_POWER_PIN = 14                                            # GP14 -> Pulsador ON/OFF SISTEMA (hacia GND)
LED_PIN = "LED"                                                 # LED onboard para feedback

mic = machine.ADC(MIC_PIN)
boton = machine.Pin(BOTON_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
boton_power = machine.Pin(BOTON_POWER_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
led = machine.Pin(LED_PIN, machine.Pin.OUT)

# DEVICE_ID = ubinascii.hexlify(machine.unique_id()).decode()
DEVICE_ID = "id_prueba"

# Config en memoria ram de valores por defecto
cfg = {
    "umbral_volumen": 45,                                       # 10-100%
    "duracion_audio": 3,                                        # Segundos de grabación
    "modo_disparo": "manual",                                   # "manual" (sólo pulsador), "auto" (sólo micrófono), "ambos" (solo para testeo)
    "sistema_activo": True                                      # True = Activo, False = Apagado
}

# Captura y procesamiento de los audios
def capturar_buffer_audio(duracion_seg, sample_rate=8000):
    muestras = duracion_seg * sample_rate
    intervalo_us = int(1000000 / sample_rate)                   
    buffer = bytearray(muestras)
    
    print(f"\n[AUDIO] Grabando clip ({duracion_seg}s a {sample_rate}Hz)...")
    led.value(1)                                                
    # Uso 8 bits de los 16 que lee el ADC
    for i in range(muestras):
        t_inicio = time.ticks_us()
        buffer[i] = mic.read_u16() >> 8
        while time.ticks_diff(time.ticks_us(), t_inicio) < intervalo_us:
            pass
            
    led.value(0)
    
    # Post-procesamiento de centrado y ganancia del audio tomado
    for i in range(muestras):
        val = (buffer[i] - 97) * 2 + 128
        buffer[i] = 255 if val > 255 else (0 if val < 0 else val)
    print("[AUDIO] Procesamiento completado.")
    return buffer

# La función para medir el ruido usa voltaje pico a pico
# Durante 50 ms el bucle muestrea el micro para encontrar el mínimo y el máximo
# La diferencia entre el min y el max se convierte a voltaje entre 0 y 3,3 V y mapeo a %
def medir_nivel_ruido(ventana_ms=50):
    min_val, max_val = 65535, 0
    inicio = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), inicio) < ventana_ms:
        val = mic.read_u16()
        if val < min_val: min_val = val
        if val > max_val: max_val = val
    voltaje_p2p = ((max_val - min_val) / 65535.0) * 3.3
    return min(100, int((voltaje_p2p / 2.0) * 100))

# Capturo el audio y lo convierto a texto ASCII Base64. Limpio RAM para evitar consumo alto
async def disparar_envio_audio(client):
    try:
        gc.collect()
        buffer = capturar_buffer_audio(cfg["duracion_audio"])
        b64_data = ubinascii.b2a_base64(buffer).decode().strip()
        
        del buffer
        gc.collect()
        
        topico = f"{DEVICE_ID}/audio"
        print(f"[MQTT] Publicando audio ({len(b64_data)} bytes Base64) -> {topico}")

        for _ in range(3):
            led.toggle()
            await asyncio.sleep_ms(80)

        await client.publish(topico, b64_data, qos=1)
        print("[MQTT] Transmisión exitosa.")

    except Exception as e:
        print(f"[ERROR] Falló el envío de audio: {type(e).__name__} - {e}")
    finally:
        led.value(0)
        gc.collect()

# Esta es la tarea que corre todo el tiempo y evalua si debe o no dispararse la alarma
async def loop_monitoreo(client):
    grabando = False
    contador_ruido_sostenido = 0
    
    while True:
        if not cfg["sistema_activo"]:
            await asyncio.sleep_ms(250)
            continue

        if not grabando:
            # 1. Disparo manual por pulsador GP15
            disparo_boton = (boton.value() == 0) and (cfg["modo_disparo"] in ["manual", "boton", "ambos"])
            
            # 2. Disparo automático por ruido
            disparo_auto = False
            if cfg["modo_disparo"] in ["auto", "ambos"]:
                nivel = medir_nivel_ruido(ventana_ms=50)
                if nivel >= cfg["umbral_volumen"]:
                    contador_ruido_sostenido += 1
                    print(f"[AUDIO] Ruido detectado: {nivel}% (Muestra {contador_ruido_sostenido}/6 - Umbral: {cfg['umbral_volumen']}%)")
                else:
                    if contador_ruido_sostenido > 0:
                        contador_ruido_sostenido -= 1
                
                # Requiere aprox 300ms de ruido continuo para evitar falsas alarmas por golpes secos
                if contador_ruido_sostenido >= 6:
                    print(f"\n[ALERTA] Ruido sostenido superó el {cfg['umbral_volumen']}%.")
                    disparo_auto = True
                    contador_ruido_sostenido = 0
            
            if disparo_boton or disparo_auto:
                grabando = True
                if disparo_boton:
                    print("\n[SYS] Disparo manual por pulsador detectado.")
                await disparar_envio_audio(client)
                print("[SYS] Enfriamiento antirebote (5s)...")
                await asyncio.sleep(5)
                grabando = False
                contador_ruido_sostenido = 0
                
        await asyncio.sleep_ms(50)

# Monitoreo del botón de encendido/apagado
async def loop_boton_power(client):
    estado_ant = boton_power.value()
    while True:
        estado_act = boton_power.value()
        if estado_ant == 1 and estado_act == 0:
            cfg["sistema_activo"] = not cfg["sistema_activo"]
            estado_str = "ON" if cfg["sistema_activo"] else "OFF"
            print(f"\n[PWR] Cambio físico de estado -> Sistema {estado_str}")
            
            try:
                await client.publish(f"{DEVICE_ID}/estado", estado_str, qos=1, retain=True)
            except Exception as e:
                print(f"[ERROR] No se pudo publicar el estado: {e}")
            
            if cfg["sistema_activo"]:
                for _ in range(2):
                    led.value(1); await asyncio.sleep_ms(80); led.value(0); await asyncio.sleep_ms(80)
            else:
                led.value(1); await asyncio.sleep_ms(500); led.value(0)
            
            await asyncio.sleep(1)
        estado_ant = estado_act
        await asyncio.sleep_ms(50)

# Tarea donde escucho la red mediante MQTT asíncrono
async def handle_messages(client):
    async for topic, msg, retained in client.queue:
        t = topic.decode()
        m = msg.decode().strip()
        
        # Ignoro eco del propio estado si no cambia
        if t.endswith("/estado") and retained:
            m_low = m.lower()
            if (m_low in ["on", "1", "true"] and cfg["sistema_activo"]) or \
               (m_low in ["off", "0", "false"] and not cfg["sistema_activo"]):
                continue
            
        print(f"[MQTT] Comando recibido -> {t.split('/')[-1].upper()}: {m}")
        
        try:
            if t.endswith("/umbral"):
                nuevo_val = max(10, min(100, int(m)))
                if cfg["umbral_volumen"] != nuevo_val:
                    cfg["umbral_volumen"] = nuevo_val
                    print(f"[SYS] Nuevo umbral -> {nuevo_val}%")
            elif t.endswith("/modo") or t.endswith("/modo_disparo"):
                m_low = m.lower()
                if m_low in ["manual", "boton", "auto", "ambos"]:
                    modo_final = "manual" if m_low == "boton" else m_low
                    if cfg["modo_disparo"] != modo_final:
                        cfg["modo_disparo"] = modo_final
                        print(f"[SYS] Modo -> {modo_final.upper()}")
            elif t.endswith("/estado"):
                m_low = m.lower()
                if m_low in ["on", "1", "true"] and not cfg["sistema_activo"]:
                    cfg["sistema_activo"] = True
                    print("[PWR] Sistema ENCENDIDO remotamente.")
                elif m_low in ["off", "0", "false"] and cfg["sistema_activo"]:
                    cfg["sistema_activo"] = False
                    print("[PWR] Sistema APAGADO remotamente.")
        except ValueError:
            print("[ERROR] Valor de comando inválido.")

async def manage_connection(client):
    while True:
        await client.up.wait()
        client.up.clear()

        estado_str = "ON" if cfg["sistema_activo"] else "OFF"
        print(f"\n[MQTT] Conectado exitosamente | ID: {DEVICE_ID} | Estado: {estado_str} | Modo: {cfg['modo_disparo'].upper()}")

        try:
            await client.publish(f"{DEVICE_ID}/estado", estado_str, qos=1, retain=True)
        except Exception as e:
            print(f"[ERROR] Falla al sincronizar estado: {e}")

        # Suscripción a los tópicos de control en tiempo real
        await client.subscribe(f"{DEVICE_ID}/umbral", 1)
        await client.subscribe(f"{DEVICE_ID}/modo", 1)
        await client.subscribe(f"{DEVICE_ID}/modo_disparo", 1)
        await client.subscribe(f"{DEVICE_ID}/estado", 1)

async def main(client):
    asyncio.create_task(manage_connection(client))
    asyncio.create_task(handle_messages(client))
    asyncio.create_task(loop_monitoreo(client))
    asyncio.create_task(loop_boton_power(client))

    while True:
        try:
            await client.connect()
            while True:
                await asyncio.sleep(1)
        except OSError:
            print("[MQTT] Intentando reconectar en 5s...")
            await asyncio.sleep(5)

# Configuración MQTT
config['queue_len'] = 10
config['ssl'] = True
config['port'] = 18216
config['subs_cb'] = lambda *_: None
config['wifi_coro'] = lambda *_: asyncio.sleep(0)
config['connect_coro'] = lambda *_: asyncio.sleep(0)

client = MQTTClient(config)

try:
    print("[SYS] Iniciando sistema...")
    asyncio.run(main(client))
finally:
    client.close()
    asyncio.new_event_loop()