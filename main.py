# main.py
import uasyncio as asyncio
import machine
import dht
import json
import ubinascii
import os

from mqtt_as import MQTTClient
from mqtt_local import config 

# CONFIGURACIÓN DE PINES
DHT_PIN = 15                                                    # Sensor
RELAY_PIN = 16                                                  # Relay
LED_PIN = "LED"                                                 # LED on board

d = dht.DHT22(machine.Pin(DHT_PIN))
relay = machine.Pin(RELAY_PIN, machine.Pin.OUT, value=1)        # Relay activo en bajo (arranca apagado)
led = machine.Pin(LED_PIN, machine.Pin.OUT)

DEVICE_ID = ubinascii.hexlify(machine.unique_id()).decode()     # ID del micro
CONFIG_FILE = "config.json"                                     # Archivo para guardar config. en mem. no vol.

default_config = {                                              # Config. por defecto si no hay archivo
    "setpoint": 25.0,                                           # Temp. objetivo
    "periodo": 10.0,                                            # Intervalo de lectura de datos
    "modo": "auto",                                             # Modo (auto o manual)
    "rele": 0                                                   # Estado del relay
}

# DEFINICIÓN DE FUNCIONES
def load_config():                                              # Cargo desde JSON, si no existe, lo creo
    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f)
    except (OSError, ValueError):                               # Si el archivo no existe o está roto
        save_config(default_config)
        return default_config.copy()

def save_config(cfg):                                           # Guardo la config. en la flash del micro
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f)

cfg = load_config()                                             # Cargo la config. al encender el micro

if cfg["rele"] == 1:                                            # Aseguro sincronía del relay al iniciar
    relay.value(0)
else:
    relay.value(1)

# TAREAS ASÍNCRONAS
async def blink_led():                                          # Destello el LED tras recibir la orden
    for _ in range(15):
        led.toggle()
        await asyncio.sleep_ms(200)
    led.value(0)

async def handle_messages(client):                              # Proceso la cola de mensajes MQTT por eventos
    async for topic, msg, retained in client.queue:             # Itero de forma asíncrona sobre mensajes nuevos
        t = topic.decode()                                      # Paso el tópico de formato bytes a string
        m = msg.decode().strip()                                # Limpio espacios o enters de MQTTX
        print(f"Recibido -> {t}: {m}")
        
        guardar_cambios = False                                 # Bandera: asumo que no guardo hasta validar
        
        # Acá leo los cambios enviados (escritos) desde el MQTTX para modificar el comportamiento del circuito
        try:                                                    # Intento ejecutar la conversión y lógica
            if t.endswith("/setpoint"):                         # Si el tópico termina en...   
                val = float(m)                                  # Paso a número con coma
                if val >= -273.15:                              # No puede ser menor al cero absoluto
                    cfg["setpoint"] = val                       # entonces cambio la variable determinada
                    guardar_cambios = True                      # Habilito el guardado en flash
                else:
                    print("Ignorado: Setpoint debajo del cero") # Aviso por consola
            
            elif t.endswith("/periodo"):                        
                val = float(m)                                  
                if val >= 1.0:                                  # Al menos 1 seg
                    cfg["periodo"] = val                        
                    guardar_cambios = True                      
                else:
                    print("Ignorado: Periodo inválido")         
            
            elif t.endswith("/modo"):                           
                if m in ["auto", "manual"]:                     # Solo auto o manual
                    cfg["modo"] = m                             # Cambio el modo
                    guardar_cambios = True                      
                    if cfg["modo"] == "manual":                 # Al pasar a manual, fuerzo estado guardado
                        if cfg["rele"] == 1:                    # Cambio según el estado previo
                            relay.value(0)                          
                        else:                                       
                            relay.value(1)                                      
                else:
                    print("Ignorado: Modo desconocido")         

            elif t.endswith("/rele"):                           
                val = int(m)                                    
                if val in [0, 1]:                               # Filtro binario estricto
                    cfg["rele"] = val                           # Cambio la variable
                    guardar_cambios = True                      
                    if cfg["modo"] == "manual":                 # Actualizo físicamente solo si está en manual
                        if cfg["rele"] == 1:                    # Alterno entre apagado y ecendido...
                            relay.value(0)                          
                        else:
                            relay.value(1)
                else:
                    print("Ignorado: Estado inválido")          
            
            elif t.endswith("/destello"):
                asyncio.create_task(blink_led())                # Disparo la corrutina visual
            
            if guardar_cambios:                                 # Persisto cambios en flash solo si son válidos
                save_config(cfg)                                # Escribo el JSON en la memoria no volátil
                
        except ValueError:                                      # Capturo el error si quise convertir letras a número
            print(f"Error: Valor inválido recibido en {t}")     # Aviso por consola para no colgar el código

async def manage_connection(client):                            # Maneja la reconexión y suscripciones
    while True:
        await client.up.wait()                                  # Se bloquea hasta que el broker esté UP
        client.up.clear()                                       # Bajo la bandera de entrada
        print(f"Conectado. Mi ID es: {DEVICE_ID}")              
        print("Suscribiendo a tópicos...")
        
        await client.subscribe(f"{DEVICE_ID}/setpoint", 1)      # Me suscribo a los tópicos para que el broker
        await client.subscribe(f"{DEVICE_ID}/periodo", 1)       # me mande los mensajes del MQTTX
        await client.subscribe(f"{DEVICE_ID}/modo", 1)
        await client.subscribe(f"{DEVICE_ID}/rele", 1)
        await client.subscribe(f"{DEVICE_ID}/destello", 1)

async def main_loop(client):                                    # Loop principal para sensores y lógica
    while True:
        periodo = cfg["periodo"]

        try:
            d.measure()                                         # Tomo medición del sensor
            temp = d.temperature()                              # Guardo las mediciones sensadas
            hum = d.humidity()

            if cfg["modo"] == "auto":                           # Lógica automática del termostato
                if temp > cfg["setpoint"]:
                    relay.value(0)                              # Encender relay (lógica inversa)
                    if cfg["rele"] == 0:                        # Guardo en flash solo si el estado cambió
                        cfg["rele"] = 1
                        save_config(cfg)
                else:
                    relay.value(1)                              # Apagar relé (lógica inversa)
                    if cfg["rele"] == 1:                        # Guardo en flash solo si el estado cambió
                        cfg["rele"] = 0
                        save_config(cfg)

            payload = {                                         # Empaquetado JSON y publicación unificada en MQTTX
                "temperatura": temp,
                "humedad": hum,
                "setpoint": cfg["setpoint"],
                "periodo": periodo,
                "modo": cfg["modo"],
                "rele": cfg["rele"]
            }
            msg_json = json.dumps(payload)
            
            print(f"Publicando en ID {DEVICE_ID}: {msg_json}")
            await client.publish(DEVICE_ID, msg_json, qos=0)    # QoS 0 evita cuelgues si no hay ACK

        except OSError:
            print("Error leyendo sensor DHT22")

        await asyncio.sleep(periodo)                            # Vuelvo a leer todo cada t = periodo

async def main(client):
    asyncio.create_task(manage_connection(client))              # Despacho de todas las corrutinas
    asyncio.create_task(handle_messages(client))
    asyncio.create_task(main_loop(client))

    while True:                                                 # Mantiene el cliente MQTT vivo
        try:
            await client.connect()
            while True:
                await asyncio.sleep(1)
        except OSError as e:
            print(f"Error de conexión MQTT: {e}")
            await asyncio.sleep(5)

# CONFIGURACIÓN MQTT
config['queue_len'] = 10                                        # Cola para evitar perder mensajes por ocupado 
config['ssl'] = True                                            # Activo SSL
config['subs_cb'] = lambda *_: None                             # Limpio callbacks explícitamente
config['wifi_coro'] = lambda *_: asyncio.sleep(0)               # Ignoro el sist. de detec. de conex. a WiFi
config['connect_coro'] = lambda *_: asyncio.sleep(0)

client = MQTTClient(config)

try:
    asyncio.run(main(client))
finally:
    client.close()
    asyncio.new_event_loop()