import math
import os, threading, time, json
from datetime import datetime
from flask import Flask
import telebot
from telebot.types import BotCommand, InlineKeyboardMarkup, InlineKeyboardButton
import binance.client
binance.client.Client.ping = lambda self: {}
from binance.client import Client

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("BINANCE_TESTNET_API_KEY")
API_SECRET = os.getenv("BINANCE_TESTNET_API_SECRET")
PROXY = os.getenv("PROXY_URL")
MY_CHAT_ID = 8132255561

app = Flask(__name__)
bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
requests_params = {"timeout": 30}
if PROXY:
    requests_params["proxies"] = {"http": PROXY, "https": PROXY}
client = Client(API_KEY, API_SECRET, testnet=True, requests_params=requests_params)
client.API_URL = 'https://testnet.binance.vision/api'

AUTO = False
MONTO_PCT = 0.20
STOPLOSS_PCT = 0.02
TAKE_PROFIT_PCT = 0.012  # V3.8: 1.2%
AUTO_SELL_PCT = 0.008   # V3.8: 0.8% para venta auto si lleva 2h
MONTO_MINIMO = 5.5
last_trade = 0
positions = {}
historial_trades = []
avisos = {}  # symbol -> ultimo aviso TP (cooldown 30 min)

ESTADO_FILE = "estado.json"
HISTORIAL_FILE = "historial.json"

def guardar_todo():
    try:
        with open(ESTADO_FILE, "w") as f:
            json.dump({"positions": positions, "AUTO": AUTO, "last_trade": last_trade}, f)
        with open(HISTORIAL_FILE, "w") as f:
            json.dump(historial_trades, f)
    except Exception as e:
        print(f"Error guardando: {e}")

def cargar_todo():
    global positions, AUTO, last_trade, historial_trades
    try:
        if os.path.exists(ESTADO_FILE):
            with open(ESTADO_FILE, "r") as f:
                data = json.load(f)
                positions = data.get("positions", {})
                AUTO = data.get("AUTO", False)
                last_trade = data.get("last_trade", 0)
                # Compatibilidad con V3.7 que no tenia tiempo
                for sym in positions:
                    if 'time' not in positions[sym]:
                        positions[sym]['time'] = time.time()
        if os.path.exists(HISTORIAL_FILE):
            with open(HISTORIAL_FILE, "r") as f:
                historial_trades = json.load(f)
        print(f"Cargado: {len(positions)} posiciones, {len(historial_trades)} trades")
    except Exception as e:
        print(f"Error cargando: {e}")

def configurar_menu():
    try:
        print("Configurando menu desde Github...")
        bot.delete_my_commands()
        time.sleep(1)
        comandos = [
            BotCommand("start", "Menu principal"),
            BotCommand("auto_on", "Activa modo automatico 15min"),
            BotCommand("auto_off", "Pausa modo automatico"),
            BotCommand("estado", "Ver saldo y posiciones"),
            BotCommand("forzar", "Fuerza 1 compra ahora"),
            BotCommand("retirar", "Vende todo manual"),
            BotCommand("vender", "Vende una: /vender FRAXUSDT"),
            BotCommand("dejar", "Deja correr ganancia"),
            BotCommand("historial", "Ver ultimas operaciones"),
            BotCommand("ganancias", "Resumen de profit"),
            BotCommand("recuperar", "Sincroniza con Binance"),
        ]
        bot.set_my_commands(comandos)
        print("✅ Menu configurado correctamente")
    except Exception as e:
        print(f"Error configurando menu: {e}")

def limpiar_fantasmas():
    global positions
    try:
        account = client.get_account()
        balances_reales = {b['asset']: float(b['free']) for b in account['balances'] if float(b['free']) > 0.00001}
        fantasmas = []
        for sym in list(positions.keys()):
            asset = sym.replace('USDT','')
            if asset not in balances_reales and sym[:-4] not in balances_reales:
                if balances_reales.get(asset, 0) == 0:
                    fantasmas.append(sym)
        for f in fantasmas:
            print(f"Limpiando fantasma: {f}")
            del positions[f]
        if fantasmas:
            guardar_todo()
    except Exception as e:
        print(f"Error limpiando fantasmas: {e}")

def buscar_mejor_moneda():
    try:
        print("🔍 Buscando monedas...")
        limpiar_fantasmas()
        tickers = client.get_ticker()
        blacklist = ['USDCUSDT','BUSDUSDT','DAIUSDT','TUSDUSDT','FDUSDUSDT','USDEUSDT']
        candidatos = []
        for t in tickers:
            sym = t['symbol']
            if not sym.endswith('USDT'): continue
            if sym in blacklist: continue
            if sym in positions: continue
            try:
                vol = float(t['quoteVolume'])
                change = float(t['priceChangePercent'])
                if vol > 1000000 and change > -5 and change < 20:
                    candidatos.append(t)
            except: continue
        candidatos = sorted(candidatos, key=lambda x: float(x['priceChangePercent']), reverse=True)
        if candidatos:
            top = candidatos[0]
            print(f"✅ Candidata: {top['symbol']} {top['priceChangePercent']}%")
            return top['symbol'], float(top['priceChangePercent'])
        return None, 0
    except Exception as e:
        print(f"❌ Error buscando: {e}")
        return None, 0

def ajustar_cantidad(symbol, cantidad_bruta):
    try:
        info = client.get_symbol_info(symbol)
        lot_filter = [f for f in info['filters'] if f['filterType']=='LOT_SIZE'][0]
        step_size = float(lot_filter['stepSize'])
        precision = int(round(-math.log(step_size, 10), 0)) if step_size < 1 else 0
        if precision < 0: precision = 0
        cantidad = math.floor(cantidad_bruta * (10**precision)) / (10**precision)
        if cantidad == 0: cantidad = step_size
        return cantidad
    except:
        return cantidad_bruta

def vender_posicion(symbol):
    """Vende una posición. Si vale menos que el mínimo de Binance (NOTIONAL),
    la marca como polvo, la quita de positions y no truena el resto."""
    info = positions[symbol]
    curr = float(client.get_symbol_ticker(symbol=symbol)['price'])
    # Saldo real disponible (puede ser menor que info['qty'] por comisiones)
    asset = symbol[:-4] if symbol.endswith('USDT') else symbol
    try:
        free = float(client.get_asset_balance(asset=asset)['free'])
    except Exception:
        free = info['qty']
    qty = ajustar_cantidad(symbol, min(info['qty'], free))
    # Filtro NOTIONAL: valor mínimo de la orden en USDT
    try:
        sinfo = client.get_symbol_info(symbol)
        nf = [f for f in sinfo['filters'] if f['filterType'] in ('NOTIONAL','MIN_NOTIONAL')][0]
        min_notional = float(nf.get('minNotional', 5))
    except Exception:
        min_notional = 5.0
    valor = qty * curr
    if qty <= 0 or valor < min_notional:
        del positions[symbol]
        guardar_todo()
        return f"🧹 {symbol}: polvo de {valor:.2f} USDT (mínimo {min_notional:.0f}), no se puede vender. Posición cerrada en el bot."
    client.order_market_sell(symbol=symbol, quantity=qty)
    gan = (curr - info['price']) / info['price'] * 100
    gan_usdt = (curr - info['price']) * qty
    historial_trades.append({"par": symbol, "tipo": "MANUAL", "ganancia_pct": round(gan,2), "ganancia_usdt": round(gan_usdt,4), "fecha": datetime.now().strftime("%Y-%m-%d %H:%M")})
    del positions[symbol]
    guardar_todo()
    return f"✅ Vendido {symbol} con {gan:.2f}% ({gan_usdt:+.4f} USDT)"


def ejecutar_compra_autonoma(symbol):
    try:
        balance = client.get_account()
        usdt_balance = float([b for b in balance['balances'] if b['asset']=='USDT'][0]['free'])
        if usdt_balance < MONTO_MINIMO:
            print(f"Saldo insuficiente: {usdt_balance}")
            return False
        monto_20pct = usdt_balance * MONTO_PCT
        if monto_20pct >= 11:
            monto_usdt = monto_20pct
            modo = f"20%"
        else:
            monto_usdt = usdt_balance * 0.9 if usdt_balance < 12 else max(MONTO_MINIMO, monto_20pct)
            modo = "MINIMO"
        ticker = client.get_symbol_ticker(symbol=symbol)
        precio = float(ticker['price'])
        cantidad_bruta = monto_usdt / precio
        cantidad = ajustar_cantidad(symbol, cantidad_bruta)
        client.order_market_buy(symbol=symbol, quantity=cantidad)
        if symbol in positions:
            old = positions[symbol]
            total_qty = old['qty'] + cantidad
            avg_price = (old['price']*old['qty'] + precio*cantidad) / total_qty
            positions[symbol] = {'price': avg_price, 'qty': total_qty, 'time': old.get('time', time.time())}
        else:
            positions[symbol] = {'price': precio, 'qty': cantidad, 'time': time.time()}
        guardar_todo()
        bot.send_message(MY_CHAT_ID, f"🤖 AUTO COMPRÉ: {symbol} x{cantidad} @ {precio}\n💵 Monto: {monto_usdt:.2f} USDT - Modo: {modo}\nSaldo: {usdt_balance - monto_usdt:.2f} USDT")
        return True
    except Exception as e:
        bot.send_message(MY_CHAT_ID, f"❌ Error AUTO comprando {symbol}: {e}")
        return False

def check_ganancias():
    while True:
        try:
            for symbol in list(positions.keys()):
                info = positions[symbol]
                curr_price = float(client.get_symbol_ticker(symbol=symbol)['price'])
                ganancia_pct = (curr_price - info['price']) / info['price']
                tiempo_holding = time.time() - info.get('time', time.time())
                horas = tiempo_holding / 3600

                # 1. STOPLOSS -2%
                if ganancia_pct <= -STOPLOSS_PCT:
                    try:
                        msg = vender_posicion(symbol)
                        bot.send_message(MY_CHAT_ID, f"🛑 STOPLOSS -2% en {symbol}\nVendido en {curr_price}")
                    except Exception as e:
                        print(f"Error SL {symbol}: {e}")

                # 2. V3.8 AUTO-SELL 0.8% despues de 2 horas
                elif ganancia_pct >= AUTO_SELL_PCT and horas >= 2:
                    try:
                        msg = vender_posicion(symbol)
                        gan_usdt = (curr_price - info['price'])*info['qty']
                        bot.send_message(MY_CHAT_ID, f"⚡ AUTO-VENTA SCALPER en {symbol}\n+{ganancia_pct*100:.2f}% (+{gan_usdt:.4f} USDT) despues de {horas:.1f}h\nAsegurando profit!")
                    except Exception as e:
                        print(f"Error auto-sell {symbol}: {e}")

                # 3. AVISO 1.2% para que tu decidas
                elif ganancia_pct >= TAKE_PROFIT_PCT:
                    if time.time() - avisos.get(symbol, 0) >= 1800:
                        avisos[symbol] = time.time()
                        kb = InlineKeyboardMarkup()
                        kb.row(InlineKeyboardButton(f"💸 Vender {symbol}", callback_data=f"vender:{symbol}"),
                               InlineKeyboardButton("👌 Dejar", callback_data=f"dejar:{symbol}"))
                        bot.send_message(MY_CHAT_ID, f"💰 ¡+{ganancia_pct*100:.2f}% en {symbol}!\nEntrada: {info['price']} -> Ahora: {curr_price}\nLleva {horas:.1f}h", reply_markup=kb)

        except Exception as e:
            print(f"Check error: {e}")
        time.sleep(60)

def comprar_autonomo():
    try:
        symbol, change = buscar_mejor_moneda()
        if symbol:
            return ejecutar_compra_autonoma(symbol)
        else:
            print("No hay candidatas")
            return False
    except Exception as e:
        print(f"Error comprar_autonomo: {e}")
        return False

def auto_loop():
    global last_trade
    print("🚀 auto_loop V3.8 iniciado")
    while True:
        try:
            if AUTO:
                tiempo_pasado = time.time() - last_trade
                print(f"[{datetime.now().strftime('%H:%M:%S')}] AUTO={AUTO} | Hace {tiempo_pasado/60:.1f} min | Pos: {len(positions)}")
                if tiempo_pasado >= 900:
                    result = comprar_autonomo()
                    if result:
                        last_trade = time.time()
                    else:
                        last_trade = time.time() - 720
                    guardar_todo()
        except Exception as e:
            print(f"❌ Error auto_loop: {e}")
        time.sleep(30)

@app.route('/')
def home(): 
    return f"Shinito V3.8 SCALPER 0.8%/1.2% - AUTO:{AUTO} Pos:{len(positions)} - {datetime.now()}"

@bot.message_handler(commands=['start'])
def start(m): bot.reply_to(m, "🔥 Shinito V3.8 SCALPER!\n/auto_on - Activa\n/auto_off - Pausa\n/estado - Saldo\n/forzar - Compra\n/retirar - Vende todo\n/historial - Trades\nTP: 1.2% aviso | Auto-sell: 0.8% + 2h")

@bot.message_handler(commands=['auto_on'])
def auto_on(m):
    global AUTO, last_trade
    AUTO=True
    last_trade = time.time() - 900
    guardar_todo()
    bot.reply_to(m, "✅ AUTO V3.8 SCALPER ACTIVADO\nAviso en +1.2%\nAuto-venta en +0.8% despues de 2h\nSL -2%")

@bot.message_handler(commands=['auto_off'])
def auto_off(m):
    global AUTO; AUTO=False
    guardar_todo()
    bot.reply_to(m, "⏸️ AUTO apagado")
    
@bot.message_handler(commands=['forzar'])
def forzar(m):
    try:
        bot.reply_to(m, "🔎 Forzando...")
        symbol, change = buscar_mejor_moneda()
        if not symbol:
            bot.reply_to(m, "No hay candidatas")
            return
        ok = ejecutar_compra_autonoma(symbol)
        if ok: bot.reply_to(m, f"✅ Compra: {symbol} (+{change:.2f}%)")
    except Exception as e:
        bot.reply_to(m, f"Error: {e}")
        
@bot.message_handler(commands=['retirar'])
def retirar(m):
    if not positions:
        bot.reply_to(m, "No hay posiciones")
        return
    for symbol in list(positions.keys()):
        try:
            bot.reply_to(m, vender_posicion(symbol))
        except Exception as e:
            bot.reply_to(m, f"Error retirar {symbol}: {e}")


@bot.message_handler(commands=['vender'])
def vender_cmd(m):
    partes = m.text.split()
    if len(partes) < 2:
        bot.reply_to(m, "Uso: /vender FRAXUSDT  (o /retirar para vender todo)")
        return
    symbol = partes[1].upper()
    if not symbol.endswith('USDT'): symbol += 'USDT'
    if symbol not in positions:
        bot.reply_to(m, f"No tienes posición en {symbol}")
        return
    try:
        bot.reply_to(m, vender_posicion(symbol))
    except Exception as e:
        bot.reply_to(m, f"Error vender {symbol}: {e}")

@bot.callback_query_handler(func=lambda c: c.data.startswith(('vender:', 'dejar:')))
def botones(c):
    accion, symbol = c.data.split(':', 1)
    if accion == 'dejar':
        avisos[symbol] = time.time()
        bot.answer_callback_query(c.id, f"Dejando correr {symbol}")
        bot.send_message(MY_CHAT_ID, f"👌 {symbol} sigue corriendo. Te aviso en 30 min si sigue arriba.")
        return
    if symbol not in positions:
        bot.answer_callback_query(c.id, "Esa posición ya no existe")
        return
    try:
        msg = vender_posicion(symbol)
        bot.answer_callback_query(c.id, "Vendido")
        bot.send_message(MY_CHAT_ID, msg)
    except Exception as e:
        bot.answer_callback_query(c.id, "Error al vender")
        bot.send_message(MY_CHAT_ID, f"Error vender {symbol}: {e}")

@bot.message_handler(commands=['dejar'])
def dejar(m): bot.reply_to(m, "👌 Dejando correr la ganancia")

@bot.message_handler(commands=['estado'])
def estado(m):
    try:
        b = client.get_asset_balance(asset='USDT')
        msg = f"USDT: {float(b['free']):.2f} | AUTO: {AUTO}\n"
        if positions:
            for s,i in positions.items():
                curr = float(client.get_symbol_ticker(symbol=s)['price'])
                pct = (curr-i['price'])/i['price']*100
                horas = (time.time() - i.get('time', time.time()))/3600
                msg += f"{s}: {pct:.2f}% ({horas:.1f}h)\n"
        else:
            msg += "Sin posiciones"
        bot.reply_to(m, msg)
    except Exception as e:
        bot.reply_to(m, f"Error estado: {e}")

@bot.message_handler(commands=['historial'])
def historial(m):
    try:
        if not historial_trades:
            bot.reply_to(m, "📊 Sin trades aún.")
            return
        total_usdt = sum([t.get('ganancia_usdt',0) for t in historial_trades])
        msg = f"📊 HISTORIAL ({len(historial_trades)} trades)\nGanancia total: {total_usdt:.4f} USDT\n\n"
        for t in historial_trades[-10:]:
            msg += f"{t['fecha']} | {t['par']} {t['tipo']} {t['ganancia_pct']}% (+{t['ganancia_usdt']} USDT)\n"
        bot.reply_to(m, msg)
    except Exception as e:
        bot.reply_to(m, f"Error historial: {e}")

@bot.message_handler(commands=['ganancias'])
def ganancias(m):
    try:
        if not historial_trades:
            bot.reply_to(m, "Sin ganancias aún")
            return
        total = sum([t.get('ganancia_usdt',0) for t in historial_trades])
        b = client.get_asset_balance(asset='USDT')
        actual = float(b['free'])
        hoy = sum(t.get('ganancia_usdt',0) for t in historial_trades if t.get('fecha','').startswith(datetime.now().strftime('%Y-%m-%d')))
        msg = f"💰 GANANCIAS\nHoy: {hoy:.4f} USDT\nTotal historial: {total:.4f} USDT\nUSDT libre: {actual:.2f} (no incluye posiciones abiertas ni saldos recuperados)\nTrades: {len(historial_trades)}"
        bot.reply_to(m, msg)
    except Exception as e:
        bot.reply_to(m, f"Error ganancias: {e}")

@bot.message_handler(commands=['recuperar'])
def recuperar(m):
    try:
        account = client.get_account()
        balances = [b for b in account['balances'] if float(b['free']) > 0 and b['asset'] != 'USDT']
        msg = "🔄 Sincronizando...\n"
        for bal in balances:
            asset = bal['asset']
            symbol = asset + "USDT"
            try:
                free = float(bal['free'])
                if free == 0: continue
                if symbol not in positions:
                    curr = float(client.get_symbol_ticker(symbol=symbol)['price'])
                    if free * curr < 10:  # polvo / saldo de prueba de testnet
                        continue
                    positions[symbol] = {'price': curr, 'qty': free, 'time': time.time()}
                    msg += f"Recuperado: {symbol} x{free} ({free*curr:.2f} USDT)\n"
            except: continue
        guardar_todo()
        bot.reply_to(m, msg + "\n✅ Recuperación completa.")
    except Exception as e:
        bot.reply_to(m, f"Error recuperar: {e}")

def arranque_automatico():
    """Al iniciar: recupera posiciones >10 USDT y prende AUTO solo."""
    global AUTO, last_trade
    try:
        account = client.get_account()
        candidatas = []
        for bal in account['balances']:
            asset, free = bal['asset'], float(bal['free'])
            if asset in ('USDT','USDC','TUSD','FDUSD','DAI','BUSD','USDP','SNXXB','XAUT','PAXG','WBTC') or free <= 0: continue
            symbol = asset + 'USDT'
            if symbol in positions: continue
            try:
                curr = float(client.get_symbol_ticker(symbol=symbol)['price'])
                if free * curr >= 10:
                    candidatas.append((free * curr, symbol, curr, free))
            except Exception:
                continue
        for valor, symbol, curr, free in sorted(candidatas, reverse=True)[:10]:
            positions[symbol] = {'price': curr, 'qty': free, 'time': time.time()}
        AUTO = True
        last_trade = time.time() - 900
        guardar_todo()
        bot.send_message(MY_CHAT_ID, f"🚀 Shinito reinició en AUTO solo. Posiciones recuperadas: {len(positions)}")
    except Exception as e:
        print(f"Error arranque automatico: {e}")


def run_bot():
    while True:
        try:
            print("Iniciando bot polling...")
            bot.remove_webhook()
            time.sleep(3)
            bot.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=10)
        except Exception as e:
            print(f"Polling crash: {e}")
            time.sleep(10)

if __name__ == "__main__":
    cargar_todo()
    configurar_menu()
    arranque_automatico()
    threading.Thread(target=auto_loop, daemon=True).start()
    threading.Thread(target=check_ganancias, daemon=True).start()
    threading.Thread(target=run_bot, daemon=True).start()
    app.run(host="0.0.0.0", port=10000)
