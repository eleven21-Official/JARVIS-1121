"""Manual Windows acceptance test, read-only, no JARVIS or Gemini required."""
import argparse
from pathlib import Path
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.whatsapp_notifications import Monitor

class Console:
    def write_log(self,text): pass  # monitor itself emits count only
    def show_content(self,title,text): print(title+'\n'+text)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds',type=int,default=45)
    parser.add_argument('--show',action='store_true',help='Print private previews locally at the end')
    args=parser.parse_args()
    if not 1 <= args.seconds <= 300: parser.error('seconds must be 1..300')
    monitor=Monitor(); console=Console(); print(monitor.start(console))
    try:
        until=time.monotonic()+args.seconds
        while time.monotonic()<until and monitor.state!='error': time.sleep(.25)
        print(monitor.status())
        if args.show: print(monitor.show(console))
    except KeyboardInterrupt: pass
    finally: monitor.stop(timeout=1)
