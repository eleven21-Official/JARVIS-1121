"""Read-only notification tool. Does not send or generate replies."""
from core.whatsapp_notifications import MONITOR

PLUGIN = {
    'name': 'whatsapp_monitor',
    'description': 'Control read-only WhatsApp Desktop notification monitoring. on/off/status, show recent previews locally (read), or enable/disable generic voice alerts (voice_on/voice_off). This tool does not send. Fixed auto-reply is separate (whatsapp_auto_reply); stopping monitoring disables it. Only enable on explicit user request.',
    'parameters': {'type': 'OBJECT', 'properties': {'status': {'type': 'STRING', 'enum': ['on','off','status','read','voice_on','voice_off'], 'description': 'Monitoring action; read displays previews locally without sending contents to Gemini.'}}, 'required': ['status']},
}


def run(parameters, player=None, session_memory=None):
    if not isinstance(parameters, dict):
        return 'Invalid monitoring request.'
    action = parameters.get('status')
    if action == 'on':
        return MONITOR.start(player)
    if action == 'off':
        return MONITOR.stop()
    if action == 'status':
        return MONITOR.status()
    if action == 'read':
        return MONITOR.show(player)
    if action in ('voice_on', 'voice_off'):
        return MONITOR.set_voice(action == 'voice_on')
    return 'Invalid monitoring action. Use whatsapp_auto_reply for fixed auto-reply controls.'
