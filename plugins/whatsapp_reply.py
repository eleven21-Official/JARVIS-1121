"""Contextual AI generation deferred to V2; implementation retained in core."""
PLUGIN={'name':'whatsapp_reply','description':'Contextual AI reply is disabled in Version 1.0 and reserved for Version 2. Do not call; use whatsapp_auto_reply for explicit fixed away response controls instead.', 'parameters':{'type':'OBJECT','properties':{'status':{'type':'STRING','enum':['status']}},'required':['status']}}
def run(parameters,player=None,session_memory=None):
    return 'Contextual AI reply disabled in V1. No API request or send.'
