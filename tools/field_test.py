#!/usr/bin/env python3
"""F7: prove di robustezza sul campo (piano-FW-bridge.md, fase F7). Riusa il collegamento di bridge_test.py.

Sottocomandi:
  burst   4 KB di comandi scritti di fila (V?\\n ripetuto). Il bridge deve rifiutare con 0x81 quello che non
          sta nel buffer, senza bloccarsi; a spada svuotata un WR? deve rispondere normalmente.
  cut     disconnette il client a metà di una risposta lunga (c? f? w?), si riconnette e controlla che la
          prima risposta sia quella al nuovo comando (nessun dato vecchio). Ripetuto --cycles volte.
  watch   per prove a mano (spada spenta e riaccesa, OTG staccato e ricollegato): legge lo stato via BLE e
          il log del bridge dalla UART (--log COMx, 115200) e misura i ritardi:
            - da "spada collegata/scollegata" nel log alla notifica di stato (obiettivo: entro 1 s);
            - da "nuovo dispositivo" a "spada collegata" nel log (riapertura, obiettivo: entro 2 s).
Per i 20 minuti di comandi continui basta bridge_test.py: python tools/bridge_test.py --count 4800
(circa 250 ms a comando con la NXT).

Uso:
    python tools/field_test.py burst
    python tools/field_test.py cut --cycles 10
    python tools/field_test.py watch --log COM7 --minutes 5
"""

import argparse
import asyncio
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import bridge_test as bt  # noqa: E402

ANSI = re.compile(r"\x1b\[[0-9;]*m")


async def open_link(args):
    replies = bt.Replies()
    link = bt.BleLink(args)
    await link.open(replies.feed)
    return link, replies


async def burst(args):
    link, replies = await open_link(args)
    st = await link.status()
    print("Stato iniziale:", bt.status_text(st))
    data = b"V?\n" * 1366   # 4098 byte
    accepted = 0
    refused = {}
    other = []
    worst = 0.0
    t0 = time.perf_counter()
    for i in range(0, len(data), link.max_write):
        chunk = data[i:i + link.max_write]
        t = time.perf_counter()
        try:
            await link.client.write_gatt_char(bt.NUS_RX, chunk, response=True)
            accepted += len(chunk)
        except Exception as e:  # noqa: BLE001
            code = bt.att_error(e)
            if code:
                refused[code] = refused.get(code, 0) + 1
            else:
                other.append(str(e))
        worst = max(worst, time.perf_counter() - t)
    print(f"Scritti {len(data)} byte in {(time.perf_counter() - t0) * 1000:.0f} ms: "
          f"accettati {accepted}, rifiutati {refused or 'nessuno'}, altri errori {other or 'nessuno'}.")
    print(f"Scrittura più lenta: {worst * 1000:.0f} ms")

    print("Attendo che la spada smaltisca i comandi accettati (silenzio di 2 s, al massimo 10 min)...")
    t_end = time.perf_counter() + 600
    while time.perf_counter() < t_end:
        seen = replies.received
        await asyncio.sleep(2)
        if replies.received == seen:
            break
    print(f"Risposte ricevute: {replies.lines.qsize()} righe in coda, {replies.received} byte")
    await replies.drain()
    r = await bt.transact(link, replies, [bt.READ_ONLY[0]], 3.0)
    st = await link.status()
    print("WR? dopo il carico:", r["error"] or r["lines"])
    print("Stato finale:", bt.status_text(st))
    ok = not other and worst < 2.0 and not r["error"] and not link.disconnected
    print("ESITO:", "superata" if ok else "NON superata")
    await link.close()


async def cut(args):
    stale = failed = 0
    for n in range(1, args.cycles + 1):
        link, replies = await open_link(args)
        await link.write(b"c?\nf?\nw?\n")
        t_end = time.perf_counter() + 3
        while replies.received == 0 and time.perf_counter() < t_end:
            await asyncio.sleep(0.005)
        got = replies.received
        await link.client.disconnect()
        await asyncio.sleep(args.wait)
        link, replies = await open_link(args)
        st = await link.status()
        r = await bt.transact(link, replies, [bt.READ_ONLY[0]], 3.0)
        bad = r["error"]
        if bad:
            failed += 1
            if "inatteso" in bad:
                stale += 1
        print(f"ciclo {n}: disconnesso dopo {got} byte; nuova connessione: {bt.status_text(st)}; "
              f"WR? -> {bad or r['lines']}")
        await link.close()
    print(f"ESITO: {args.cycles - failed}/{args.cycles} cicli puliti, risposte vecchie {stale}")


class UartLog:
    """Legge il log del bridge dalla UART con l'ora del PC."""

    def __init__(self, port, loop, sink):
        import serial
        self.ser = serial.Serial(port, 115200, timeout=0.2)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(loop, sink), daemon=True)
        self.thread.start()

    def run(self, loop, sink):
        buf = b""
        while not self.stop.is_set():
            # read(1) torna appena arriva un byte; poi si prende il resto: niente attese da 0,2 s sulla riga
            first = self.ser.read(1)
            if first:
                buf += first + self.ser.read(self.ser.in_waiting)
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = ANSI.sub("", line.decode("latin-1")).strip()
                loop.call_soon_threadsafe(sink, time.perf_counter(), text)


async def watch(args):
    events = []   # (t, tipo, testo)
    loop = asyncio.get_running_loop()

    def on_log(t, text):
        kind = None
        if "nuovo dispositivo" in text:
            kind = "log:new"
        elif "spada collegata" in text and "(simulato)" not in text:
            kind = "log:conn"
        elif "spada scollegata" in text:
            kind = "log:disc"
        elif " E (" in " " + text or "errore" in text.lower() or "fallit" in text.lower():
            kind = "log:err"
        if kind:
            events.append((t, kind, text))
            print(f"  [log]   {text}")

    uart = UartLog(args.log, loop, on_log)
    link, replies = await open_link(args)
    last = [None]
    orig = link.on_status

    def on_status(c, data):
        orig(c, data)
        st = bt.decode_status(bytes(data))
        if st is not None and st["saber"] != last[0]:
            events.append((time.perf_counter(), "st:conn" if st["saber"] else "st:disc", bt.status_text(st)))
        last[0] = st["saber"] if st else None

    await link.client.stop_notify(bt.STATUS_CHAR)
    await link.client.start_notify(bt.STATUS_CHAR, on_status)
    st = await link.status()
    last[0] = st["saber"] if st else None
    print(f"Osservo per {args.minutes} min. Stato: {bt.status_text(st)}. Spegni/riaccendi la spada o stacca/riattacca l'OTG.")
    try:
        await asyncio.sleep(args.minutes * 60)
    finally:
        uart.stop.set()
        print("\nRiepilogo")
        for kind_log, kind_st, label in (("log:conn", "st:conn", "collegata"), ("log:disc", "st:disc", "scollegata")):
            for t, k, _ in events:
                if k != kind_log:
                    continue
                near = [ts - t for ts, ks, _ in events if ks == kind_st and abs(ts - t) < 5]
                d = min(near, key=abs) if near else None
                txt = f"{d * 1000:+.0f} ms" if d is not None else "nessuna notifica entro 5 s"
                print(f"  spada {label}: log -> notifica {txt}" + ("" if d is None or abs(d) <= 1 else "  <-- oltre 1 s"))
        news = [t for t, k, _ in events if k == "log:new"]
        conns = [t for t, k, _ in events if k == "log:conn"]
        for tn in news:
            after = [tc for tc in conns if tc >= tn]
            if after:
                d = after[0] - tn
                print(f"  riapertura: nuovo dispositivo -> spada collegata {d * 1000:.0f} ms"
                      + ("" if d <= 2 else "  <-- oltre 2 s"))
            else:
                print("  riapertura: nuovo dispositivo senza 'spada collegata' successivo")
        errs = [x for _, k, x in events if k == "log:err"]
        print(f"  righe di errore nel log: {len(errs)}")
        for x in errs[:30]:
            print(f"    {x}")
        await link.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", help="indirizzo del bridge (default: il primo che pubblica il NUS)")
    ap.add_argument("--name", default="SaberBridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("burst")
    c = sub.add_parser("cut")
    c.add_argument("--cycles", type=int, default=10)
    c.add_argument("--wait", type=float, default=0.0, help="pausa tra disconnessione e riconnessione, in s")
    w = sub.add_parser("watch")
    w.add_argument("--log", required=True, metavar="COMx", help="porta dell'adattatore USB-UART (log del bridge)")
    w.add_argument("--minutes", type=float, default=5)
    args = ap.parse_args()
    asyncio.run({"burst": burst, "cut": cut, "watch": watch}[args.cmd](args))


if __name__ == "__main__":
    main()
