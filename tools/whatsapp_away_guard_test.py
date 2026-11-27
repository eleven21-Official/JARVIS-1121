"""Read-only probe of the production Away header guard. No clicks, drafts or Send."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.whatsapp_notifications import Preview
from plugins import _whatsapp_name_search as search


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--contact',required=True)
    parser.add_argument('--preview',required=True,help='Exact newest incoming message, copied locally from a test notification.')
    parser.add_argument('--legacy-direction-check',action='store_true',help='Also probe the older optional direction helper; it is not the production guard.')
    args=parser.parse_args()
    if sys.platform!='win32':
        print('Windows Desktop required. No UI action.'); return 2
    import uiautomation as ui, psutil as ps, win32gui as gui
    try:
        with ui.UIAutomationInitializerInThread(), search.query_session():
            win=search._active_window(ui,ps,gui)
            if win is None:
                print('No unique WhatsApp window. Open the test chat manually. No UI action.'); return 2
            p=Preview(('local-probe','0','0'),args.contact,args.preview,False)
            ok=search._away_notification_match(ui,win,args.contact,p)
            print('PRODUCTION_AWAY_GUARD='+('PASS' if ok else 'SKIP')+'; read-only header probe only, not end-to-end dispatch; no draft or send.')
            if args.legacy_direction_check:
                legacy=search._away_private_incoming(ui,win,args.contact,p)
                print('LEGACY_DIRECTION_CHECK='+('PASS' if legacy else 'SKIP')+'; not used by production dispatch.')
            return 0 if ok else 1
    except Exception as exc:
        print('AWAY_GUARD=UNAVAILABLE; '+type(exc).__name__+'; no draft or send.'); return 2
if __name__=='__main__': raise SystemExit(main())
