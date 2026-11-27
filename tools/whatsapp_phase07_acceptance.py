"""Launch the installed JARVIS UI with a bounded Phase 07 acceptance session.

No activation is automatic: use the normal voice command and physical HUD gate.
Default blocks auto-reply transport. --allow-one-fixed-reply permits at most one
attempt to the exact approved contact; all other recipients remain blocked in
this test process. Existing production settings and cooldown records are kept.
"""
import argparse
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--contact',required=True)
    parser.add_argument('--allow-one-fixed-reply',action='store_true',
                        help='Use only after explicit approval of recipient and unchanged TEMPLATE.')
    args=parser.parse_args()
    from core.whatsapp_auto_reply import AUTO, TEMPLATE, contact_key, safe_name, send_existing
    if not safe_name(args.contact): parser.error('An exact saved private contact name is required.')
    stamp=time.strftime('%Y%m%d_%H%M%S')
    folder=ROOT/'diagnostics'/('phase07_live_'+stamp)
    folder.mkdir(parents=True,exist_ok=False)
    os.environ['JARVIS_WHATSAPP_PERF_LOG']=str(folder/'perf.jsonl')
    os.environ['JARVIS_WHATSAPP_OPERATION_LOG']=str(folder/'operations.jsonl')
    stop=threading.Event(); lock=threading.Lock(); used=False
    start=time.perf_counter()

    def bounded_send(name,cancel):
        nonlocal used
        with lock:
            if (not args.allow_one_fixed_reply or used
                    or contact_key(name)!=contact_key(args.contact)):
                AUTO._log('skip',name,reason='live acceptance recipient/budget restriction')
                return 'status=failed action=whatsapp_message sent=false reason="Live acceptance restriction; no UI action started."'
            used=True
        AUTO._log('acceptance_transport_admitted',name,reason='one approved fixed-template attempt')
        return send_existing(name,cancel)

    AUTO.send=bounded_send
    def resources():
        import psutil
        process=psutil.Process()
        process.cpu_percent()
        with (folder/'resources.jsonl').open('a',encoding='utf-8') as stream:
            while not stop.wait(1):
                try:
                    io=process.io_counters(); memory=process.memory_info()
                    row={'at_seconds':time.perf_counter()-start,'pid':process.pid,
                         'cpu_percent':process.cpu_percent(),'rss_bytes':memory.rss,
                         'read_bytes':io.read_bytes,'write_bytes':io.write_bytes,
                         'threads':process.num_threads(),'system_cpu_percent':psutil.cpu_percent(),
                         'system_memory_percent':psutil.virtual_memory().percent}
                    stream.write(json.dumps(row)+'\n'); stream.flush()
                except Exception as exc:
                    stream.write(json.dumps({'resource_error':type(exc).__name__})+'\n'); stream.flush()
    threading.Thread(target=resources,name='phase07-resource-sampler',daemon=True).start()
    print('PHASE07_ACCEPTANCE_FOLDER='+str(folder),flush=True)
    print('REAL WINDOWS SESSION; auto-reply transport '+('ONE ATTEMPT ALLOWED' if args.allow_one_fixed_reply else 'BLOCKED'),flush=True)
    print('Exact fixed reply: '+TEMPLATE,flush=True)
    try:
        runpy.run_path(str(ROOT/'main.py'),run_name='__main__')
    finally:
        AUTO.disable(); stop.set()


if __name__=='__main__': main()
