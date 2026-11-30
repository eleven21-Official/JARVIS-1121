"""Fixed away response; local enable approval, no AI message generation."""
from core.whatsapp_auto_reply import AUTO
from core.whatsapp_notifications import _exception_metadata
PLUGIN={'name':'whatsapp_auto_reply','description':('Only explicit user requests: control fixed English AK away auto-reply. Enable without contact name starts global Away Mode after physical HUD confirmation; optional exact contact name selects old contact-only mode. Global mode matches notification names to exact contact-info chats; identity is not independently verified; ambiguous notifications skipped. Never invoke on notification or model initiative. off disables and reports the session; report reads it. status reports runtime state. Explicit owner disable cooldown / allow repeat replies: cooldown_off; enable cooldown / stop repeat replies: cooldown_on. These only change reply policy, never enable Away Mode. No notification or model initiative may change policy. preview shows fixed text. available stops auto-reply and shows local reminder contacts; clear_reminders explicitly clears list. No contextual AI or chat history. UI plugin OFF stops future work on next poll. No retry.'),
'parameters':{'type':'OBJECT','properties':{'status':{'type':'STRING','enum':['on','off','status','preview','available','report','clear_reminders','cooldown_off','cooldown_on']},'contact_name':{'type':'STRING','description':'Optional exact contact name; omit for global Away Mode.'}},'required':['status']}}

def run(parameters,player=None,session_memory=None):
    try:
        AUTO.bind_player(player)
        if not isinstance(parameters,dict) or set(parameters)-{'status','contact_name'}:
            return 'Invalid auto-reply request. No action.'
        action=parameters.get('status')
        if action=='on':
            if 'contact_name' in parameters:
                return AUTO.request_enable(parameters['contact_name'])
            return AUTO.request_global() if AUTO._ready() else AUTO.request_global_when_ready(player)
        if action in ('cooldown_on','cooldown_off'):
            if 'contact_name' in parameters: return 'Cooldown is a global reply policy; omit contact name. No change.'
            return AUTO.set_cooldown(action=='cooldown_on')
        if action=='off': return AUTO.report(player,stop=True)
        if action=='status': return AUTO.status()
        if action=='preview': return AUTO.preview(player)
        if action=='available':
            if AUTO.activity or AUTO.global_on: return AUTO.report(player,stop=True)
            return AUTO.remind(player)
        if action=='report': return AUTO.report(player)
        if action=='clear_reminders': return AUTO.clear_reminders()
        return 'Invalid auto-reply action. No change.'
    except Exception as exc:
        try:
            AUTO._log('plugin_failed', **_exception_metadata(exc))
        except Exception:
            pass
        return ('WhatsApp Away Mode could not complete that control request ('+
                type(exc).__name__+'). Check Away Mode status before retrying.')
