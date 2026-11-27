import unittest
from unittest.mock import patch
from core.whatsapp_notifications import Preview
from plugins import _whatsapp_name_search as ns

class NotificationMatchTests(unittest.TestCase):
    def p(self,sender="God",message="Hi",ambiguous=False):
        return Preview(("app","1","fingerprint"),sender,message,ambiguous)
    def check(self,p,header=(True,[{"contact_info_exact":True}]),name="God"):
        with patch.object(ns,"_header_details",return_value=header) as h, patch.object(ns,"_typed_nodes",side_effect=AssertionError("No bubble scan allowed")):
            result=ns._away_notification_match(None,None,name,p)
            return result,h.call_count
    def test_valid_notification(self): self.assertEqual(self.check(self.p()),(True,1))
    def test_manual_send_unchanged(self): self.assertEqual(self.check(None),(True,0))
    def test_ambiguous(self): self.assertEqual(self.check(self.p(ambiguous=True)),(False,0))
    def test_wrong_sender(self): self.assertEqual(self.check(self.p(sender="Other")),(False,0))
    def test_empty_message(self): self.assertEqual(self.check(self.p(message=" ")),(False,0))
    def test_wrong_header(self): self.assertEqual(self.check(self.p(),(False,[{"contact_info_exact":True}])),(False,1))
    def test_generic_or_group_header(self): self.assertEqual(self.check(self.p(),(True,[{"exact_title_line":True}])),(False,1))
    def test_missing_header(self): self.assertEqual(self.check(self.p(),(True,[])),(False,1))
    def test_invalid_source(self): self.assertEqual(self.check(Preview(("","1","f"),"God","Hi",False)),(False,0))
    def test_header_failure_propagates(self):
        with patch.object(ns,"_header_details",side_effect=RuntimeError("stale")):
            with self.assertRaises(RuntimeError): ns._away_notification_match(None,None,"God",self.p())
class GlobalFlowTests(unittest.TestCase):
    def test_global_activation_multiple_contacts_report_and_stop(self):
        import tempfile, time
        from pathlib import Path
        from unittest.mock import Mock
        from core.whatsapp_notifications import Monitor
        from core.whatsapp_auto_reply import AutoReply, Cooldown, AWAY_PREVIEW
        monitor=Monitor(); monitor.state="running"
        observed=[]
        def send(name,cancel):
            observed.append((name, AWAY_PREVIEW.get().sender))
            return "status=unverified send_invoked=true sent=unknown"
        with tempfile.TemporaryDirectory() as d:
            auto=AutoReply(lambda:monitor,lambda:True,send,Cooldown(Path(d)/"db.sqlite"))
            gate=Mock(return_value="[CONFIRMATION_PENDING] Review HUD")
            try:
                auto.request_global(gate)
                auto.offer([Preview(("app","1","f"),"God","Hi",False)])
                self.assertFalse(observed)
                self.assertIn("ON",gate.call_args.args[3]())
                auto.offer([Preview(("app","2","f"),"God","Hi",False),Preview(("app","3","f"),"Hari Bro","Hi",False),Preview(("app","4","f"),"Group","Hi",True)])
                end=time.monotonic()+2
                while auto.invoked<2 and time.monotonic()<end: time.sleep(.005)
                self.assertEqual(observed,[("God","God"),("Hari Bro","Hari Bro")])
                auto.offer([Preview(("app","5","f"),"God","Again",False)])
                self.assertEqual(len(auto.queue),0)
                report=auto.report(stop=True)
                self.assertIn("OFF",report); self.assertIn("God",report); self.assertIn("Hari Bro",report); self.assertIn("ambiguous notification",report)
                self.assertFalse(auto.global_on)
            finally:
                auto.disable()
                if auto.thread: auto.thread.join(2)

if __name__=="__main__": unittest.main()
