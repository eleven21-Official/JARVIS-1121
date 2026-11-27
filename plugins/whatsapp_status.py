"""Read-only WhatsApp Desktop compatibility tool for Mark 57.
No chat reading, keyboard actions, sending, or cloud calls are performed here.
"""
import importlib
import platform

PLUGIN = {
    'name': 'whatsapp_status',
    'description': 'Check WhatsApp Desktop readiness, local automation dependencies and notification access status. Use only for WhatsApp status or readiness requests; never use for sending, replying or reading chats.',
    'parameters': {'type': 'OBJECT', 'properties': {}},
}


def _available(name):
    try:
        return importlib.import_module(name), 'available'
    except Exception as exc:
        return None, type(exc).__name__


def inspect_status():
    result = {'platform': platform.system(), 'whatsapp_process': 'not checked',
              'whatsapp_window': 'not checked', 'notification_access': 'not checked',
              'verified_send': 'not tested', 'dependencies': {}}
    if result['platform'] != 'Windows':
        return result
    modules = {}
    for name in ('psutil', 'uiautomation', 'winsdk.windows.ui.notifications.management', 'google.genai'):
        modules[name], result['dependencies'][name] = _available(name)
    ps = modules['psutil']
    pids = set()
    if ps:
        try:
            for proc in ps.process_iter(['pid', 'name']):
                if 'whatsapp' in (proc.info.get('name') or '').lower():
                    pids.add(proc.info['pid'])
            result['whatsapp_process'] = 'detected' if pids else 'not detected by process name'
        except Exception as exc:
            result['whatsapp_process'] = 'check failed: ' + type(exc).__name__
    ui = modules['uiautomation']
    if ui:
        try:
            with ui.UIAutomationInitializerInThread():
                windows = ui.GetRootControl().GetChildren()
                found = False
                for window in windows:
                    try:
                        if window.ProcessId in pids or 'whatsapp' in (window.Name or '').lower():
                            found = True
                            break
                    except Exception:
                        continue
                result['whatsapp_window'] = 'candidate detected (not identity verified)' if found else 'not detected; open WhatsApp Desktop and retry'
        except Exception as exc:
            result['whatsapp_window'] = 'check failed: ' + type(exc).__name__
    win = modules['winsdk.windows.ui.notifications.management']
    if win:
        try:
            listener = win.UserNotificationListener.current
            access = listener.get_access_status()
            result['notification_access'] = str(getattr(access, 'name', access))
        except Exception as exc:
            result['notification_access'] = 'check failed: ' + type(exc).__name__
    return result


def run(parameters, player=None, session_memory=None):
    try:
        r = inspect_status()
        deps = ', '.join(k + ': ' + v for k, v in r['dependencies'].items())
        return ('WhatsApp diagnostic only. OS: ' + r['platform'] + '. Process: ' + r['whatsapp_process']
                + '. Window: ' + r['whatsapp_window'] + '. Notification permission: ' + r['notification_access']
                + '. Dependencies: ' + (deps or 'not checked') + '. Sending and auto-reply are not enabled by this plugin.')
    except Exception as exc:
        return 'WhatsApp status check failed: ' + type(exc).__name__
