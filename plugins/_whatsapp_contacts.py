"""Local, explicitly registered contact aliases. Never uploaded to the repository."""
import os,json,unicodedata
from pathlib import Path
from plugins._whatsapp_phase3 import normalize_phone, _self_number

def path():
    return Path(os.environ['LOCALAPPDATA'])/'JarvisWhatsApp'/'contacts.json'

def key(name):
    if not isinstance(name,str) or not name.strip() or len(name)>100 or any(ord(c)<32 for c in name):
        raise ValueError('Provide the exact registered contact name.')
    return unicodedata.normalize('NFC',name.strip()).casefold()

def load():
    p=path()
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}

def lookup(name):
    record=load().get(key(name))
    if not record:
        raise ValueError('Contact not registered. Register the exact WhatsApp header name and number locally; no message attempted.')
    digits=normalize_phone(record['phone'])
    if digits==_self_number() or digits=='919876543210':
        raise ValueError('Invalid registered contact; use self for your own number.')
    return '+'+digits,record['name']

def register(name,phone):
    k=key(name); digits=normalize_phone(phone)
    if digits==_self_number() or digits=='919876543210' or k.endswith(' (you)'):
        raise ValueError('Use self for your own number; example numbers not allowed.')
    records=load()
    if k in records and records[k]['phone']!='+'+digits:
        raise ValueError('Name already registered to a different number; no overwrite.')
    records[k]={'name':name.strip(),'phone':'+'+digits}
    p=path(); p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_suffix('.tmp'); tmp.write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf-8'); os.replace(tmp,p)
