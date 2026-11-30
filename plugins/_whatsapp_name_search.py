"""Search WhatsApp Desktop by exact visible chat name. No phone registry."""
import os, sys, time
from core import outcome
from plugins import _whatsapp_phase3 as wa
from plugins._whatsapp_uia import query_nodes, QueryUnavailable, query_session, record_query_failure
from core import whatsapp_perf as perf
from core import whatsapp_operations as operations

ACTION = 'whatsapp_message'


@perf.measure('webview_surface_detection')
def _query_surface(ui,win):
    """Read the real browser provider, avoiding repeated WinUI proxy trees.

    The native input/foreground target remains the verified WhatsApp host.
    This only chooses the accessibility query root; it never activates a view.
    """
    import psutil
    import win32gui as gui
    import win32process
    host=int(win.NativeWindowHandle or 0)
    _,host_pid=win32process.GetWindowThreadProcessId(host)
    process=psutil.Process(host_pid)
    if process.name().casefold()=='msedgewebview2.exe' and gui.GetClassName(host)=='Chrome_WidgetWin_1':
        return win
    if process.name().casefold()!='whatsapp.root.exe':
        raise QueryUnavailable('Query root is not a verified WhatsApp host.')
    bounds=gui.GetWindowRect(host); views=[]
    def visit(hwnd,unused):
        try:
            if not gui.IsWindowVisible(hwnd) or gui.GetClassName(hwnd)!='Chrome_WidgetWin_1':
                return
            _,pid=win32process.GetWindowThreadProcessId(hwnd)
            candidate=psutil.Process(pid)
            q=gui.GetWindowRect(hwnd)
            if (candidate.name().casefold()=='msedgewebview2.exe' and candidate.ppid()==host_pid
                    and bounds[0]<=q[0]<q[2]<=bounds[2] and bounds[1]<=q[1]<q[3]<=bounds[3]
                    and q[2]-q[0]>=(bounds[2]-bounds[0])*.8
                    and q[3]-q[1]>=(bounds[3]-bounds[1])*.8):
                views.append(hwnd)
        except Exception:
            return
    gui.EnumWindows(visit,None)
    if len(views)!=1:
        raise QueryUnavailable('No unique host-owned WebView accessibility surface.')
    return ui.ControlFromHandle(views[0])


def _typed_nodes(ui,win,kinds,limit=512,include_labels=True,*,recover_stale=True):
    """Bounded read-only recovery for verified top-level WebView snapshots.

    Search result subtrees have their own whole-snapshot retry in _rows;
    never reuse a stale grid reference or layer retries inside that operation.
    No click, input, focus change or Send is retried here.
    """
    operations.check_cancelled()
    top_level=bool(int(win.NativeWindowHandle or 0))
    attempts=3 if top_level and recover_stale else 1
    for attempt in range(attempts):
        operations.check_cancelled()
        try:
            with perf.span('targeted_uia_discovery'):
                root=_query_surface(ui,win) if top_level else win
                records=query_nodes(ui,root,kinds,limit=limit,include_labels=include_labels)
        except QueryUnavailable as exc:
            record_query_failure(exc,stage='query_surface')
            if attempt+1>=attempts or not _stale_cached_result(exc):
                print('[WhatsApp UIA] discovery stopped; kinds='+','.join(kinds),flush=True)
                raise
            operations.check_cancelled()
            print('[WhatsApp UIA] stale read-only snapshot; rediscovering '+','.join(kinds)
                  +' ('+str(attempt+1)+'/2)',flush=True)
            perf.event('root_snapshot_recovery',attempt=attempt+1)
            time.sleep((.12,.25)[attempt])
            continue
        operations.check_cancelled()
        perf.event('targeted_uia_results',controls=len(records))
        return records


def _header_details_original(ui, win, name):
    """Require a unique top-right conversation title, not a search result or message.

    Known Desktop layout exposes a wide chat-info button. Read its first text
    line as well as its accessible name, with duplicate UIA wrappers collapsed.
    Never accept a substring, a subtitle alone, or a matching chat list row.
    """
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    want=_norm(name)
    if not want or w<350 or h<300: return False,[]
    nodes=_typed_nodes(ui,win,('ButtonControl','HeaderControl','HeaderItemControl','TextControl'),limit=3000); candidates={}
    for c,rect,label,kind in nodes:
        l,t,rr,bb=rect
        if kind not in ('ButtonControl','HeaderControl','HeaderItemControl'): continue
        if not (x+w*.20<l<rr<=r+3 and y<=t<bb<=y+min(125,h*.23)
                and rr-l>=w*.25 and 22<=bb-t<=100): continue
        candidates.setdefault(rect,[]).append((c,_norm(label),kind))
    details=[]; verified=[]
    for rect,controls in candidates.items():
        labels={lab for _,lab,_ in controls if lab}
        children={}
        for c,cr,lab,kind in nodes:
            if kind!='TextControl' or not lab or not _contains_rect(rect,cr): continue
            # Require actual ancestry, not merely overlapping screen bounds.
            try:
                parent=c.GetParentControl()
                for _ in range(12):
                    if parent is None: break
                    if wa._rect(parent)==rect and parent.ControlTypeName in ('ButtonControl','HeaderControl','HeaderItemControl'):
                        children.setdefault(cr,set()).add(_norm(lab)); break
                    parent=parent.GetParentControl()
            except Exception: continue
        line=[]; conflicting=False
        if children:
            # Prefer leaf text so nested text wrappers don't duplicate titles.
            leaves={q:v for q,v in children.items() if not any(q!=z and _contains_rect(q,z) for z in children)}
            if leaves:
                first=min(q[1] for q in leaves)
                line=sorted((q,v) for q,v in leaves.items() if abs(q[1]-first)<=5)
        parts=[]; last=None
        for q,vals in line:
            if len(vals)!=1 or (last is not None and q[0]<last): conflicting=True; break
            # A separate distant text column is not part of the contact title.
            if last is not None and q[0]-last>max(18,(q[3]-q[1])*1.2): break
            parts.append(next(iter(vals))); last=q[2]
        reconstructed=_norm(' '.join(parts))
        # A button's exact accessible name is the existing supported case.
        # Alternatively the actual first title line must match exactly.
        exact_label=labels=={want}
        exact_line=not conflicting and bool(parts) and reconstructed==want
        # Never treat a matching subtitle as a title: only first line can match.
        # A different first line overrides the exact-label fallback if exposed.
        ok=not conflicting and (exact_line or (exact_label and not parts))
        details.append({'rect':rect,'types':sorted({k for _,_,k in controls}),
                        'exact_button_name':exact_label,'title_fragments':len(parts),
                        'exact_title_line':exact_line,'conflicting_text':conflicting})
        if ok: verified.append(rect)
    # Multiple wide header regions are ambiguous, even when just one matches.
    return len(candidates)==1 and len(verified)==1, details



def _header_status(text):
    """Recognize only a complete presence/status line, never arbitrary suffixes."""
    import re
    value=_norm(text)
    return bool(re.fullmatch(r"(?:last seen (?:today|yesterday) at \d{1,2}:\d{2}(?: [ap]m)?|online|typing(?:\.{3}|…)?|recording audio(?:\.{3}|…)?)", value))


def _raw_labels(c, read_text=False):
    labels=[]
    try: labels.append(c.Name or '')
    except Exception: pass
    try:
        legacy=c.GetLegacyIAccessiblePattern()
        if legacy is not None: labels.append(legacy.Name or '')
    except Exception: pass
    if read_text: labels.extend(wa._values(c))
    return {v.strip() for v in labels if isinstance(v,str) and v.strip()}


def _header_details(ui,win,name):
    """Read the live chat-info button directly; do not rely on root-tree parents."""
    # The observed exact chat-info label is verified with live provider reads.
    # Do not traverse the complete message history before checking that header.
    details=[]
    x,y,r,b=wa._rect(win); w=r-x; h=b-y; want=_norm(name)
    if not want or w<350 or h<300: return False,details
    buttons={}
    for c,rect,lab,kind in _typed_nodes(ui,win,('ButtonControl','HeaderControl','HeaderItemControl')):
        l,t,rr,bb=rect
        if kind in ('ButtonControl','HeaderControl','HeaderItemControl') and x+w*.20<l<rr<=r+3 and y<=t<bb<=y+min(125,h*.23) and rr-l>=w*.25 and 22<=bb-t<=100:
            buttons.setdefault(rect,[]).append(c)
    if len(buttons)!=1: return False,details
    rect,controls=next(iter(buttons.items())); labels=set(); texts={}; statuses=set(); visited=0
    # The wide button is a UIA subtree; traverse it directly even if the main
    # root tree has stale/duplicate wrappers or truncated traversal.
    for button in controls:
        labels.update(_raw_labels(button))
        try: stack=list(button.GetChildren())
        except Exception: stack=[]
        while stack and visited<180:
            c=stack.pop(); visited+=1
            try:
                try: stack.extend(c.GetChildren())
                except Exception: pass
                q=wa._rect(c)
                if c.IsOffscreen or not c.IsEnabled or not _contains_rect(rect,q) or q[2]<=q[0] or q[3]<=q[1]: continue
                kind=c.ControlTypeName
                if kind in ('TextControl','GroupControl','DataItemControl','HeaderItemControl') and q[3]-q[1]<=35:
                    vals={_norm(v) for v in _raw_labels(c,kind=='TextControl')}
                    if vals:
                        if kind=='TextControl': texts.setdefault(q,set()).update(vals)
                        statuses.update(v for v in vals if _header_status(v))
                        if kind!='TextControl' and len(vals)==1: texts.setdefault(q,set()).update(vals)
            except Exception: continue
    leaves={q:v for q,v in texts.items() if not any(q!=z and _contains_rect(q,z) for z in texts)}
    title=[]; conflict=False
    if leaves:
        first=min(q[1] for q in leaves); end=None
        for q,vals in sorted((q,v) for q,v in leaves.items() if abs(q[1]-first)<=5):
            if len(vals)!=1 or (end is not None and q[0]<end): conflict=True; break
            if end is not None and q[0]-end>max(18,(q[3]-q[1])*1.2): break
            title.append(next(iter(vals))); end=q[2]
    direct=_norm(' '.join(title))
    upper_title=bool(leaves) and min((q[1]+q[3])/2 for q in leaves)<=rect[1]+.58*(rect[3]-rect[1])
    # A structured multiline accessible name can expose title and presence.
    # A flattened name is accepted ONLY with an independently exposed status.
    structured=False
    for raw in labels:
        lines=[_norm(v) for v in raw.splitlines() if v.strip()]
        if len(lines)==2 and lines[0]==want and _header_status(lines[1]): structured=True
        for status in statuses:
            if _norm(raw) in (want+' '+status,want+', '+status): structured=True
    exact_accessible={_norm(v) for v in labels}=={want}
    # Observed on the live Windows UI: the wide chat-info button has
    # accessible Name "Contact info <saved chat name>", with no children.
    # Compare the complete remaining name, never a substring or fuzzy match.
    # Reject conflicting alternate accessible names or visible title text.
    normalized_labels={_norm(v) for v in labels}
    expected_prefixed='contact info '+want
    prefixed_exact=(expected_prefixed in normalized_labels
                    and normalized_labels <= {want,expected_prefixed}
                    and all(c.ControlTypeName=='ButtonControl' for c in controls)
                    and not conflict and (not direct or (direct==want and upper_title)))
    if prefixed_exact:
        details.append({'contact_info_exact':True})
        return True,details
    # The live provider's explicit Contact info label is stronger evidence than
    # a generic title. Never let the generic-title fallback override a different
    # contact label or conflicting metadata on that same header button.
    if any(label.startswith('contact info ') for label in normalized_labels):
        details.append({'contact_info_conflict':True})
        return False,details
    ok=not conflict and ((direct==want and upper_title and direct not in statuses) or (not direct and (structured or exact_accessible)) or (direct in statuses and structured))
    details.append({'direct_children_scanned':visited,'direct_title_fragments':len(title),'direct_title_exact':direct==want,'structured_title_status_match':structured,'direct_conflict':conflict,'header_button_labels':sorted(labels)[:5], 'header_text_candidates':sorted({v for vals in texts.values() for v in vals})[:12]})
    if ok:
        return True,details
    original,original_details=_header_details_original(ui,win,name)
    return original,details+original_details


@perf.measure('header_verification')
def _header(ui,win,name):
    return _header_details(ui,win,name)[0]


@perf.measure(lambda ui,win,role: 'search_box_discovery' if role=='search' else 'composer_discovery')
def _edit_groups(ui,win,role):
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    found={}
    for c,rect,_,kind in _typed_nodes(ui,win,('EditControl',),limit=64,include_labels=False):
        if kind!='EditControl': continue
        l,t,rr,bb=rect
        if role=='search':
            match=x<=l<x+w*.35 and rr<=x+w*.5 and y+35<=t<=y+h*.27 and rr-l>=80
        else:
            match=l>x+w*.15 and t>=y+h*.78 and bb<=b+3 and rr-l>=100 and rr>x+w*.65
        if match: found.setdefault(rect,[]).append(c)
    return found

def _edit(ui,win,role):
    found=_edit_groups(ui,win,role)
    return next(iter(found.values()))[0] if len(found)==1 else None

@perf.measure('focus_verification')
def _focus_matches(ui,rect,controls=None,gui=None,win=None):
    try:
        c=ui.GetFocusedControl()
        if not (c is not None and c.ControlTypeName=='EditControl' and wa._rect(c)==rect and not c.IsOffscreen and c.IsEnabled):
            if controls is not None and gui is not None and win is not None:
                from plugins._whatsapp_focus import hosted_edit_has_focus
                return hosted_edit_has_focus(ui,gui,win,rect,controls)
            return False
        if controls is not None:
            identities={_runtime_id(edit) for edit in controls}-{None}
            return bool(identities) and _runtime_id(c) in identities
        return True
    except Exception:
        return False


def _composer_guard(ui,gui,win,name,expected):
    """Reject a changed chat or recreated edit, even inside the same HWND.

    Geometry alone is not an identity: opening another chat often reuses the
    same composer rectangle. A coarse outer PaneControl is never input proof.
    """
    try:
        foreground=int(gui.GetForegroundWindow() or 0)
        if not _header(ui,win,name) or not _conversation_foreground(ui,gui,win,name):
            return False
        current=_edit_groups(ui,win,'composer')
        if not _same_edit_identity(expected,current):
            return False
        rect,controls=next(iter(current.items()))
        return (_focus_matches(ui,rect,controls,gui,win)
                and int(gui.GetForegroundWindow() or 0)==foreground)
    except Exception:
        return False


def _make_input_guard(ui,gui,win,name,expected):
    """Capture verified element identities; re-read their live state per key.

    Walking the whole UIA tree for every character can take minutes and leaves
    a large gap before each keystroke. The observed exact chat-info label gives
    a small live check. Unsupported/structured-only titles fail closed here.
    This is not a time-based cache of recipient verification.
    """
    if not _composer_guard(ui,gui,win,name,expected):
        return None
    foreground=int(gui.GetForegroundWindow() or 0)
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    titles={}
    for c,q,_,kind in _typed_nodes(ui,win,('ButtonControl','HeaderControl','HeaderItemControl')):
        l,t,rr,bb=q
        if kind in ('ButtonControl','HeaderControl','HeaderItemControl') and x+w*.20<l<rr<=r+3 and y<=t<bb<=y+min(125,h*.23) and rr-l>=w*.25 and 22<=bb-t<=100:
            titles.setdefault(q,[]).append(c)
    if len(titles)!=1 or len(expected)!=1:
        return None
    allowed={_norm(name),'contact info '+_norm(name)}
    headers=[]
    for c in next(iter(titles.values())):
        labels={_norm(v) for v in _raw_labels(c)}
        identity=_runtime_id(c)
        if not identity or not labels or not labels<=allowed:
            return None
        headers.append((c,identity,labels,wa._rect(c)))
    rect,controls=next(iter(expected.items()))
    identities={_runtime_id(c) for c in controls}
    window_bounds=(x,y,r,b)
    if not headers or not identities or None in identities:
        return None
    def refuse(reason):
        print('[WhatsApp Input Guard] '+reason,flush=True)
        return False
    def guard():
        nonlocal rect, controls
        try:
            operations.check_cancelled()
            if int(gui.GetForegroundWindow() or 0)!=foreground:
                return refuse('foreground changed')
            for c,identity,labels,bounds in headers:
                if (_runtime_id(c)!=identity or c.IsOffscreen or not c.IsEnabled
                        or wa._rect(c)!=bounds or {_norm(v) for v in _raw_labels(c)}!=labels):
                    return refuse('header identity or label changed')
            # Keep the original identity and native focus proof. Geometry is
            # mutable when the same editor wraps to another visual line.
            if {_runtime_id(c) for c in controls}!=identities:
                return refuse('composer identity changed')
            if any(c.ControlTypeName!='EditControl' or c.IsOffscreen or not c.IsEnabled for c in controls):
                return refuse('composer not a live enabled edit')
            live_bounds={wa._rect(c) for c in controls}
            if len(live_bounds)!=1:
                return refuse('composer wrappers disagree on geometry')
            live_rect=next(iter(live_bounds))
            if live_rect!=rect:
                print('[WhatsApp Input Guard] composer geometry changed '+str(rect)+' -> '+str(live_rect),flush=True)
                if wa._rect(win)!=window_bounds:
                    return refuse('window geometry changed')
                # Only rediscover on a real geometry transition. No global
                # tree walk per character and no refocus or replacement edit.
                fresh=_edit_groups(ui,win,'composer')
                if len(fresh)!=1 or live_rect not in fresh:
                    return refuse('resized composer not uniquely rediscovered')
                fresh_controls=fresh[live_rect]
                if {_runtime_id(c) for c in fresh_controls}!=identities:
                    return refuse('resized composer identity changed')
                if not _composer_guard(ui,gui,win,name,fresh):
                    return refuse('resized composer recipient or focus not verified')
                rect,controls=live_rect,fresh_controls
                print('[WhatsApp Input Guard] same composer identity and new geometry verified',flush=True)
            if not _focus_matches(ui,rect,controls,gui,win):
                return refuse('live composer focus not verified')
            if int(gui.GetForegroundWindow() or 0)!=foreground:
                return refuse('foreground changed during verification')
            return True
        except operations.OperationCancelled:
            return refuse('operation cancelled')
        except Exception as exc:
            return refuse('guard exception: '+type(exc).__name__)

    return guard if guard() else None

@perf.measure(lambda ui,win,role,text: 'search_text_verification' if role=='search' else 'exact_text_verification')
def _role_exact(ui,win,role,text):
    groups=_edit_groups(ui,win,role)
    if len(groups)!=1: return False
    values=[v for c in next(iter(groups.values())) for v in wa._values(c)]
    return bool(values) and {v for v in values if v}==({text} if text else set())


def _guard_empty_first_input(guard,controls):
    """Preserve a draft entered while the slower input preflight was running."""
    first=True
    def checked():
        nonlocal first
        if not guard():
            return False
        if first:
            values=[v for c in controls for v in wa._values(c)]
            if not values or any(values) or not guard():
                return False
            first=False
        return True
    return checked

def _norm(text):
    import unicodedata
    return ' '.join(unicodedata.normalize('NFC',text or '').casefold().split())


def _contains_rect(a,b):
    return a[0]<=b[0] and a[1]<=b[1] and a[2]>=b[2] and a[3]>=b[3]


def _stale_cached_result(exc):
    """Only retry the documented element-unavailable metadata failure."""
    detail = exc.diagnostic or {}
    return (detail.get('query_stage') == 'cached_element_metadata'
            and any(isinstance(cause.get('hresult'), int)
                    and (cause['hresult'] & 0xffffffff) == 0x80040201
                    for cause in detail.get('causes', ())))


@perf.measure('search_result_scanning')
def _rows(ui,win,name):
    # Retry the whole read-only search snapshot, not a stale grid or a partial
    # list. Each attempt reacquires the verified WebView and its result grids.
    # This path is only called before selecting a chat, never after Send.
    for attempt in range(3):
        operations.check_cancelled()
        try:
            rows = _rows_once(ui,win,name)
            operations.check_cancelled()
            return rows
        except QueryUnavailable as exc:
            if not _stale_cached_result(exc) or attempt == 2:
                raise
            operations.check_cancelled()
            print('[WhatsApp Search] stale UIA snapshot; rediscovering read-only results ('
                  + str(attempt + 1) + '/2)', flush=True)
            perf.event('search_snapshot_recovery', attempt=attempt+1)
            time.sleep((.12,.25)[attempt])


def _rows_once(ui,win,name):
    """Only chat-section rows with exact reconstructed title; never message hits."""
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    # Scope row/text discovery to the left-hand result grids; message history
    # in the conversation pane is not part of contact search.
    grids=[]
    for c,q,_,_ in _typed_nodes(ui,win,('DataGridControl','ListControl'),limit=64,include_labels=False,recover_stale=False):
        if x<=q[0]<q[2]<=x+w*.5 and q[2]-q[0]>=100 and q[3]-q[1]>=40:
            grids.append((c,q))
    outer=[]
    for c,q in grids:
        if any(z!=q and _contains_rect(z,q) for _,z in grids):
            continue
        if not any(z==q for _,z in outer):
            outer.append((c,q))
    nodes=[]
    for grid,_ in outer:
        nodes.extend(_typed_nodes(ui,grid,('DataItemControl','ListItemControl','TextControl'),limit=1500,recover_stale=False))
    if not outer:
        nodes=_typed_nodes(ui,win,('DataItemControl','ListItemControl','TextControl'),limit=3000,recover_stale=False)
    want=_norm(name)
    sections={}
    for c,rect,label,kind in nodes:
        l,t,rr,bb=rect
        if kind=='DataItemControl' and label in ('chats','contacts','messages','groups') and x<=l<rr<=x+w*.5 and y+h*.18<=t<bb<=b+2:
            sections.setdefault((label,t),bb)
        # Section labels can be nested TextControls; use the matching row above if present.
    # The observed UI exposes the section name as text inside a DataItemControl.
    for c,rect,label,kind in nodes:
        if kind!='TextControl' or label not in ('chats','contacts','messages','groups'): continue
        l,t,rr,bb=rect
        if not (x<=l<rr<=x+w*.5 and y+h*.18<=t<bb<=b+2): continue
        try:
            p=c.GetParentControl()
            for _ in range(4):
                if p is None: break
                pr=wa._rect(p)
                if p.ControlTypeName=='DataItemControl' and _contains_rect(pr,rect) and 15<=pr[3]-pr[1]<=70:
                    sections.setdefault((label,pr[1]),pr[3]); break
                p=p.GetParentControl()
        except Exception: pass
    ordered=sorted((t,bb,label) for (label,t),bb in sections.items())
    # Conflicting section labels at the same position are ambiguous.
    if not ordered or len({t for t,_,_ in ordered})!=len(ordered): return []
    def in_chat(rect):
        previous=[(t,bb,label) for t,bb,label in ordered if t<=rect[1]]
        if not previous: return False
        _,bb,label=previous[-1]
        later=[t for t,_,_ in ordered if t>rect[1]]
        return label in ('chats','contacts') and rect[1]>=bb-2 and (not later or rect[3]<=min(later)+2)
    # Full rows have the row-sized DataItem ancestor. Nested title controls
    # expose text in separate highlighted fragments; do not substring match row names.
    candidates={}
    for row,rr,label,kind in nodes:
        l,t,e,bb=rr
        if kind not in ('DataItemControl','ListItemControl') or not (x<=l<e<=x+w*.5 and y+h*.18<=t<bb<=b+2 and e-l>=100 and 30<=bb-t<=120 and in_chat(rr)): continue
        # Only rows directly under a grid/list (or nested duplicate of that row).
        try:
            p=row.GetParentControl()
            for _ in range(4):
                if p is None: break
                if p.ControlTypeName in ('DataGridControl','ListControl'):
                    break
                if p.ControlTypeName not in ('DataItemControl','GroupControl','ListItemControl'): p=None; break
                p=p.GetParentControl()
            else: p=None
            if p is None: continue
        except Exception: continue
        # The first text line is the title. Restrict to the row's upper portion
        # and to descendants. A full row label also includes the message preview.
        texts={}
        for c,rect,lab,k in nodes:
            if k!='TextControl' or not lab or not _contains_rect(rr,rect) or not (t<=rect[1]<=t+30 and rect[3]<=t+42): continue
            try:
                p=c.GetParentControl(); inside=False
                for _ in range(10):
                    if p is None: break
                    if p.ControlTypeName==kind and wa._rect(p)==rr: inside=True; break
                    p=p.GetParentControl()
                if not inside: continue
            except Exception: continue
            texts.setdefault(rect,set()).add(_norm(lab))
        if not texts or any(len(v)!=1 for v in texts.values()): continue
        # Parent text and its split child text can coexist; keep leaf rectangles.
        leaves={q:next(iter(v)) for q,v in texts.items() if not any(q!=z and _contains_rect(q,z) for z in texts)}
        if not leaves: continue
        first=min(q[1] for q in leaves)
        line=sorted((q,v) for q,v in leaves.items() if abs(q[1]-first)<=5)
        # Prefer an exact full title when present. Otherwise join the left-to-right
        # highlighted fragments. Exclude separate timestamp/status columns by gap.
        parts=[]; last=None
        for q,v in line:
            if last is not None and q[0]-last>max(18,(q[3]-q[1])*1.2): break
            if last is not None and q[0]<last: parts=[]; break
            parts.append(v); last=q[2]
        if _norm(' '.join(parts))!=want: continue
        candidates[rr]=row
    # Collapse overlapping nested duplicates, preferring the selectable inner row.
    groups=[]
    for rect,row in candidates.items():
        match=next((g for g in groups if any(_contains_rect(q,rect) or _contains_rect(rect,q) for q,_ in g)),None)
        if match is None: groups.append([(rect,row)])
        else: match.append((rect,row))
    def preferred(g):
        for _,row in sorted(g,key=lambda v:(v[0][2]-v[0][0])*(v[0][3]-v[0][1])):
            try:
                if row.GetSelectionItemPattern() is not None: return row
            except Exception: pass
        return g[0][1]
    return [preferred(g) for g in groups]


@perf.measure('window_detection')
def _active_window(ui,ps,gui):
    # Reuse the known working helper, but recover the native foreground root
    # if UIA desktop enumeration does not return a unique candidate.
    win=wa._one_window(ui,ps)
    if win is not None: return win
    try:
        import win32process
        root=wa._native_root(gui.GetForegroundWindow())
        if not root or not gui.IsWindowVisible(root): return None
        _,pid=win32process.GetWindowThreadProcessId(root)
        if ps.Process(pid).name().casefold()!='whatsapp.root.exe': return None
        if 'whatsapp' not in gui.GetWindowText(root).casefold(): return None
        return ui.ControlFromHandle(root)
    except Exception: return None

def _exact(c,text):
    vals=wa._values(c)
    return bool(vals) and {v for v in vals if v}==({text} if text else set())


def _send_controls(ui,win,text):
    """Fresh footer discovery for named chats; Phase 03 stays unchanged."""
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    edits=_edit_groups(ui,win,'composer')
    buttons={}
    for c,q,label,_ in _typed_nodes(ui,win,('ButtonControl',)):
        if q[1]<y+h*.78 or q[3]>b+3 or q[0]<=x+w*.65 or label not in ('send','send message'):
            continue
        if c.GetInvokePattern() is not None:
            buttons.setdefault(q,[]).append(c)
    if len(buttons)!=1:
        return None,None
    bounds,controls=next(iter(buttons.items()))
    adjacent={q:cs for q,cs in edits.items() if 0<=bounds[0]-q[2]<=100
              and max(q[1],bounds[1])<min(q[3],bounds[3])}
    if len(adjacent)!=1:
        return None,None
    composers=next(iter(adjacent.values()))
    values=[v for c in composers for v in wa._values(c)]
    if not values or {v for v in values if v}!={text}:
        return None,None
    button=controls[0]
    if button.IsOffscreen or not button.IsEnabled or not _raw_labels(button) or not {_norm(v) for v in _raw_labels(button)}<={'send','send message'}:
        return None,None
    return composers[0],button

def _foreground(gui,win):
    return wa._same_foreground_window(gui,win.NativeWindowHandle,wa._native_root)

def _runtime_id(control):
    # Different UIA wrappers may represent the same underlying element.
    for obj in (control, getattr(control, 'Element', None)):
        try:
            rid=tuple(obj.GetRuntimeId())
            if rid: return rid
        except Exception: pass
    return None


def _native_link(gui, outer, inner):
    """Parent or owner relationship, not a process/title-only exception."""
    try:
        if gui.IsChild(outer, inner): return True
    except Exception: pass
    seen=set(); pending=[inner]
    while pending and len(seen)<32:
        h=pending.pop()
        if not h or h in seen: continue
        if h==outer: return True
        seen.add(h)
        for getter in (lambda:gui.GetParent(h), lambda:gui.GetWindow(h,4)):
            try: pending.append(int(getter() or 0))
            except Exception: pass
    return False


def _same_edit_identity(left,right):
    if len(left)!=1 or len(right)!=1: return False
    a={_runtime_id(c) for c in next(iter(left.values()))}-{None}
    b={_runtime_id(c) for c in next(iter(right.values()))}-{None}
    return bool(a & b)


def _conversation_foreground(ui,gui,win,name):
    """Verify the real WhatsApp host OR its associated WebView2 surface.

    Never accept an arbitrary WebView window just because its title says
    WhatsApp. Require native ownership or shared UIA element identity, and
    verify the exact conversation title in the foreground surface itself.
    """
    if _foreground(gui,win): return True
    try:
        import psutil as ps, win32process
        outer=int(win.NativeWindowHandle); fg=int(gui.GetForegroundWindow())
        if not fg or not gui.IsWindow(fg) or not gui.IsWindow(outer): return False
        if not gui.IsWindowVisible(fg) or not gui.IsWindowVisible(outer): return False
        _,host_pid=win32process.GetWindowThreadProcessId(outer)
        _,view_pid=win32process.GetWindowThreadProcessId(fg)
        if ps.Process(host_pid).name().casefold()!='whatsapp.root.exe': return False
        if ps.Process(view_pid).name().casefold()!='msedgewebview2.exe': return False
        if gui.GetClassName(fg)!='Chrome_WidgetWin_1' or 'whatsapp' not in gui.GetWindowText(fg).casefold(): return False
        view=ui.ControlFromHandle(fg)
        if view is None or not _header(ui,view,name): return False
        outer_edits=_edit_groups(ui,win,'composer'); view_edits=_edit_groups(ui,view,'composer')
        if len(outer_edits)!=1 or len(view_edits)!=1: return False
        # A separate HWND can still be the same embedded accessibility tree.
        linked=_native_link(gui,outer,fg) or _same_edit_identity(outer_edits,view_edits)
        if not linked:
            # Some WebView providers expose a native HWND on an ancestor pane.
            for c,_,_,_ in wa._nodes(ui,win):
                try:
                    if int(c.NativeWindowHandle or 0)==fg:
                        linked=True; break
                except Exception: pass
        if not linked:
            print('[WhatsApp Composer Fix] WebView detected but host relationship not proven',flush=True)
            return False
        return int(gui.GetForegroundWindow())==fg
    except Exception as e:
        print('[WhatsApp Composer Fix] WebView verification: '+type(e).__name__,flush=True)
        return False


def _set_composer_value(ui,gui,win,name,text):
    """Try targeted UIA write only into a verified empty composer.

    Return 'done', 'fallback' (still empty), or 'blocked'. Never append after
    a partial write. Recheck recipient before and after changing the draft.
    """
    if not _header(ui,win,name) or not _conversation_foreground(ui,gui,win,name): return 'blocked'
    if not _role_exact(ui,win,'composer',''): return 'blocked'
    groups=_edit_groups(ui,win,'composer')
    if len(groups)!=1: return 'blocked'
    for c in next(iter(groups.values())):
        if not _header(ui,win,name) or not _conversation_foreground(ui,gui,win,name) or not _role_exact(ui,win,'composer',''): return 'blocked'
        try:
            pattern=c.GetValuePattern()
            if pattern is None or pattern.IsReadOnly or not callable(getattr(pattern,'SetValue',None)): continue
            operations.check_cancelled()
            pattern.SetValue(text)
        except Exception as e:
            print('[WhatsApp Composer Fix] SetValue unavailable: '+type(e).__name__,flush=True)
        if _poll(lambda:_role_exact(ui,win,'composer',text),1.5):
            if not _header(ui,win,name): return 'blocked'
            print('[WhatsApp Composer Fix] exact composer text verified via UIA SetValue',flush=True)
            return 'done'
        if not _role_exact(ui,win,'composer',''): return 'blocked'
    print('[WhatsApp Composer Fix] direct write unavailable; empty composer verified',flush=True)
    return 'fallback'


def _set_search_value(ui,win,text):
    """Address the search EditControl directly; never send global keystrokes here."""
    groups=_edit_groups(ui,win,'search')
    if len(groups)!=1: return False
    if _role_exact(ui,win,'search',text):
        return True
    for c in next(iter(groups.values())):
        try:
            pattern=c.GetValuePattern()
            if pattern is None or pattern.IsReadOnly:
                continue
            setter=getattr(pattern,'SetValue',None)
            if not callable(setter): continue
            operations.check_cancelled()
            setter(text)
            # Check live tree, not stale object. WebView may expose a read-only
            # pattern or accept SetValue without updating its rendered search.
            if _poll(lambda:_role_exact(ui,win,'search',text),1.5):
                print('[WhatsApp Search V3] UIA SetValue verified',flush=True)
                return True
            print('[WhatsApp Search V3] UIA SetValue returned but text not verified',flush=True)
        except Exception as e:
            print('[WhatsApp Search V3] UIA SetValue unavailable: '+type(e).__name__,flush=True)
    return False


def _focus_snapshot(ui,gui,win,rect,stage):
    """Record actual foreground and focus without logging private chat text."""
    fg=int(gui.GetForegroundWindow() or 0)
    info={'stage':stage,'foreground_hwnd':fg,'target_hwnd':int(win.NativeWindowHandle)}
    try:
        import win32process, psutil
        _,pid=win32process.GetWindowThreadProcessId(fg)
        info.update(process=psutil.Process(pid).name(),window_class=gui.GetClassName(fg),
                    native_root=int(wa._native_root(fg) or 0))
    except Exception as e: info['native_error']=type(e).__name__
    try:
        f=ui.GetFocusedControl()
        info.update(focus_type=f.ControlTypeName,focus_rect=wa._rect(f),
                    focus_hwnd=int(f.NativeWindowHandle or 0),
                    expected_rect=rect)
    except Exception as e: info['uia_error']=type(e).__name__
    try:
        from plugins._whatsapp_diagnostics import capture_snapshot
        snapshot=capture_snapshot(ui,gui,window=win,expected_rect=rect)
        # Do not log Name/Value or message contents. Detailed read-only JSON
        # can also be captured with tools/whatsapp_diagnostics.py.
        info.update(native_focus=snapshot.get('gui_thread'),
                    uia_focus=snapshot.get('uia_focus'),
                    checks=snapshot.get('checks'))
    except Exception as exc:
        info['diagnostic_error']=type(exc).__name__
    print('[WhatsApp Focus] '+str(info),flush=True)


def _unicode_input(text, guard):
    """Windows Unicode keyboard events, no clipboard and no Enter key.

    A single SendInput call avoids splitting a message over separate focus
    transitions. Do not retry a partial input or claim delivery.
    """
    import ctypes as ct
    # Windows LONG/DWORD are 32-bit on both x86 and x64.
    U32=ct.c_uint32; I32=ct.c_int32; U16=ct.c_uint16; PTR=ct.c_size_t
    class Mouse(ct.Structure):
        _fields_=[('dx',I32),('dy',I32),('mouseData',U32),('dwFlags',U32),('time',U32),('dwExtraInfo',PTR)]
    class Keyboard(ct.Structure):
        _fields_=[('wVk',U16),('wScan',U16),('dwFlags',U32),('time',U32),('dwExtraInfo',PTR)]
    class Hardware(ct.Structure):
        _fields_=[('uMsg',U32),('wParamL',U16),('wParamH',U16)]
    class Payload(ct.Union):
        _fields_=[('mi',Mouse),('ki',Keyboard),('hi',Hardware)]
    class Input(ct.Structure):
        _fields_=[('type',U32),('payload',Payload)]
    if not text or any(ord(c)<32 or ord(c)==127 or c in '\u2028\u2029' for c in text):
        return 'Clipboardless typing supports single-line messages without control characters only.'
    encoded=text.encode('utf-16-le'); units=[int.from_bytes(encoded[i:i+2],'little') for i in range(0,len(encoded),2)]
    events=(Input*(len(units)*2))()
    for i,unit in enumerate(units):
        for j,flags in enumerate((0x0004,0x0004|0x0002)):
            event=events[2*i+j]; event.type=1; event.payload.ki=Keyboard(0,unit,flags,0,0)
    if ct.sizeof(Input)!=(40 if ct.sizeof(PTR)==8 else 28): return 'Unexpected Windows INPUT structure size.'
    user32=ct.WinDLL('user32',use_last_error=True)
    sender=user32.SendInput; sender.argtypes=[U32,ct.POINTER(Input),ct.c_int]; sender.restype=U32
    key_state=user32.GetAsyncKeyState; key_state.argtypes=[ct.c_int]; key_state.restype=ct.c_short
    if any(key_state(v)&0x8000 for v in (0x10,0x11,0x12,0x5b,0x5c)):
        return 'Release Shift, Ctrl, Alt and Windows keys before retrying.'
    if not guard(): return 'Focus changed immediately before Unicode input.'
    operations.check_cancelled()
    count=sender(len(events),events,ct.sizeof(Input))
    print(f'[WhatsApp Clipboardless] Unicode input events accepted={count}/{len(events)}',flush=True)
    if count!=len(events): return 'Windows rejected or partially accepted keyboard input; inspect draft, do not retry automatically.'
    return None


def _type_composer_without_clipboard(ui,gui,win,name,text):
    if not _header(ui,win,name) or not _role_exact(ui,win,'composer',''):
        return 'Recipient changed or composer not empty before keyboard input.'
    if not _conversation_foreground(ui,gui,win,name) and not wa._wait_for_foreground(gui,win.NativeWindowHandle,timeout=8):
        _focus_snapshot(ui,gui,win,None,'initial foreground failure')
        return 'WhatsApp foreground unavailable; no typing attempted.'
    groups=_edit_groups(ui,win,'composer')
    if len(groups)!=1: return 'No unique composer edit control.'
    rect,controls=next(iter(groups.items()))
    def verified_focus():
        fg=int(gui.GetForegroundWindow() or 0)
        if not _conversation_foreground(ui,gui,win,name): return None
        if int(gui.GetForegroundWindow() or 0)!=fg or not _focus_matches(ui,rect,controls,gui,win): return None
        return fg
    fg=verified_focus()
    if fg is None:
        for c in controls:
            if not _conversation_foreground(ui,gui,win,name): break
            try: c.SetFocus()
            except Exception as e: print('[WhatsApp Clipboardless] SetFocus '+type(e).__name__,flush=True)
            time.sleep(.12)
            fg=verified_focus()
            if fg is not None: break
    if fg is None and _conversation_foreground(ui,gui,win,name):
        # Click the live unique composer element only, never a saved coordinate.
        current=_edit_groups(ui,win,'composer')
        if len(current)==1 and rect in current and _header(ui,win,name) and _role_exact(ui,win,'composer','') and _conversation_foreground(ui,gui,win,name):
            try: current[rect][-1].Click()
            except Exception as e: print('[WhatsApp Clipboardless] edit click '+type(e).__name__,flush=True)
            time.sleep(.12); fg=verified_focus()
    if fg is None:
        _focus_snapshot(ui,gui,win,rect,'composer focus failure')
        return 'Composer focus not verified; no typing attempted.'
    # Recheck recipient and empty draft before the final fast focus guard.
    if not _header(ui,win,name) or not _role_exact(ui,win,'composer',''):
        return 'Recipient changed or composer no longer empty; no typing attempted.'
    fg=verified_focus()
    if fg is None:
        _focus_snapshot(ui,gui,win,rect,'focus lost during verification')
        return 'Composer focus changed during verification; no typing attempted.'
    guard=_make_input_guard(ui,gui,win,name,groups)
    if guard is None:
        return 'Stable recipient and composer identities unavailable; no typing attempted.'
    guard=_guard_empty_first_input(guard,controls)
    try: error=_unicode_input(text,guard)
    except Exception as e:
        _focus_snapshot(ui,gui,win,rect,'Unicode input exception')
        return 'Unicode input stopped: '+type(e).__name__+'; inspect draft before retrying.'
    if error:
        _focus_snapshot(ui,gui,win,rect,'Unicode input failure')
        return error
    if not _poll(lambda:_role_exact(ui,win,'composer',text),4) or not _header(ui,win,name):
        _focus_snapshot(ui,gui,win,rect,'post-input verification failure')
        return 'Exact draft or recipient not verified after typing; no send attempted.'
    print('[WhatsApp Clipboardless] Exact composer text verified; no clipboard used',flush=True)
    return None


@perf.measure('message_typing')
def _physical_input(text, guard):
    """Use ordinary virtual-key events, not VK_PACKET Unicode events.

    Only printable ASCII is supported here. Never press Enter or retry after
    a partial write. Every character has a fresh foreground/focus guard.
    """
    import ctypes as ct
    import pyautogui as keys
    if not text or any(not 32<=ord(c)<=126 for c in text):
        return 'Physical keyboard path supports printable ASCII only.'
    key_state=ct.WinDLL('user32').GetAsyncKeyState
    key_state.argtypes=[ct.c_int]; key_state.restype=ct.c_short
    if any(key_state(v)&0x8000 for v in (0x10,0x11,0x12,0x5b,0x5c)):
        return 'Release keyboard modifiers before typing.'
    for i,ch in enumerate(text):
        operations.check_cancelled()
        if not guard() or any(key_state(v)&0x8000 for v in (0x10,0x11,0x12,0x5b,0x5c)):
            return f'Draft, focus or modifier changed after {i} characters; no send attempted.'
        if ch.isupper():
            keys.hotkey('shift',ch.lower(),_pause=False)
        else:
            keys.write(ch,_pause=False)
        time.sleep(.005)
    print(f'[WhatsApp Physical Keys] attempted ordinary key input for {len(text)} characters',flush=True)
    return None


@perf.measure('long_ascii_batch_input')
def _long_ascii_input(ui,gui,win,name,text,groups,initial_guard):
    """Send small Unicode batches; never replay a submitted batch.

    The existing Unicode path is used for printable ASCII long messages too.
    At each boundary rediscover the SAME editor, wait for exact prefix readback,
    and require current dual-layer focus before the next batch. Never refocus,
    clear a draft, accept an outer pane alone or fall back to physical input.
    """
    if len(groups)!=1 or not text or any(not 32<=ord(c)<=126 for c in text):
        return 'Invalid long ASCII batch input; no send attempted.'
    identities={_runtime_id(c) for c in next(iter(groups.values()))}
    if not identities or None in identities:
        return 'Composer identity unavailable; no send attempted.'
    foreground=int(gui.GetForegroundWindow() or 0)
    bounds=wa._rect(win)
    def same_window():
        operations.check_cancelled()
        return (foreground!=0 and int(gui.GetForegroundWindow() or 0)==foreground
                and wa._rect(win)==bounds)
    def prepare(prefix):
        # Read-only recovery; input has not happened for this batch yet.
        for attempt in range(3):
            if not same_window() or not _header(ui,win,name):
                return None
            current=_edit_groups(ui,win,'composer')
            if len(current)!=1 or {_runtime_id(c) for c in next(iter(current.values()))}!=identities:
                return None
            if _role_exact(ui,win,'composer',prefix):
                fresh_guard=_make_input_guard(ui,gui,win,name,current)
                if fresh_guard is not None:
                    return fresh_guard
            if attempt<2:
                time.sleep(.15)
        return None
    for start in range(0,len(text),64):
        operations.check_cancelled()
        prefix=text[:start]
        if not same_window():
            return 'Long message window changed; no send attempted.'
        guard=initial_guard if start==0 else prepare(prefix)
        if guard is None:
            return f'Long message prefix or fresh composer focus not verified after {start} characters; no send attempted.'
        # Prefix must still be exact immediately before submission. The original
        # guard verifies recipient and focus again after this read-only check.
        def checked():
            return (same_window() and _role_exact(ui,win,'composer',prefix)
                    and guard() and same_window())
        error=_unicode_input(text[start:start+64],checked)
        if error:
            return error  # Never retry an input call, even if partially accepted.
        end=min(start+64,len(text))
        if not _poll(lambda: same_window() and _role_exact(ui,win,'composer',text[:end]),2):
            return f'Long message batch readback not exact after {end} characters; no send attempted.'
        print(f'[WhatsApp Long Input] exact prefix verified {end}/{len(text)}',flush=True)
    return None

def _composer_report(ui,win,name,text):
    groups=_edit_groups(ui,win,'composer')
    values=[v for controls in groups.values() for c in controls for v in wa._values(c)]
    print('[WhatsApp Physical Keys] verification '+str({'header_exact':_header(ui,win,name),
        'composer_groups':len(groups),'value_lengths':[len(v) for v in values],
        'exact_value':any(v==text for v in values),'all_empty':bool(values) and not any(values)}),flush=True)


def _type_composer_physical(ui,gui,win,name,text):
    """Click the actual verified composer before using normal keyboard keys."""
    if not _header(ui,win,name) or not _role_exact(ui,win,'composer',''):
        return 'Recipient or empty draft not verified; no typing attempted.'
    if not _conversation_foreground(ui,gui,win,name) and not wa._wait_for_foreground(gui,win.NativeWindowHandle,timeout=8):
        return 'WhatsApp foreground unavailable; no typing attempted.'
    groups=_edit_groups(ui,win,'composer')
    if len(groups)!=1 or not _header(ui,win,name) or not _role_exact(ui,win,'composer','') or not _conversation_foreground(ui,gui,win,name):
        return 'Composer or recipient changed before click.'
    rect,controls=next(iter(groups.items()))
    try:
        operations.check_cancelled()
        controls[-1].Click()
    except Exception as e:
        return 'Composer click failed: '+type(e).__name__
    print('[WhatsApp Physical Keys] clicked verified composer',flush=True)
    time.sleep(.35)
    fg=int(gui.GetForegroundWindow() or 0)
    # Accept the linked WebView only through the existing proven check.
    if not (_conversation_foreground(ui,gui,win,name) and _header(ui,win,name) and _role_exact(ui,win,'composer','') and _focus_matches(ui,rect,controls,gui,win) and int(gui.GetForegroundWindow() or 0)==fg):
        _focus_snapshot(ui,gui,win,rect,'after physical composer click')
        return 'Composer focus or recipient not verified after click; no typing attempted.'
    guard=_make_input_guard(ui,gui,win,name,groups)
    if guard is None:
        return 'Stable recipient and composer identities unavailable; no typing attempted.'
    guard=_guard_empty_first_input(guard,controls)
    try:
        if len(text)>=96 and all(32<=ord(c)<=126 for c in text):
            error=_long_ascii_input(ui,gui,win,name,text,groups,guard)
        else:
            error=_physical_input(text,guard) if all(32<=ord(c)<=126 for c in text) else _unicode_input(text,guard)
    except Exception as e:
        _focus_snapshot(ui,gui,win,rect,'physical input exception')
        return 'Keyboard input stopped: '+type(e).__name__+'; inspect draft before retrying.'
    if error:
        print('[WhatsApp Physical Keys] '+error,flush=True)
        _focus_snapshot(ui,gui,win,rect,'physical input failure')
        return error
    draft_ok=bool(_poll(lambda:_role_exact(ui,win,'composer',text),4))
    header_ok=_header(ui,win,name)
    if not draft_ok or not header_ok:
        _composer_report(ui,win,name,text)
        # Inspect the active WebView independently; do not relax final checks.
        try:
            active=int(gui.GetForegroundWindow() or 0)
            if active!=int(win.NativeWindowHandle) and _conversation_foreground(ui,gui,win,name):
                print('[WhatsApp Physical Keys] foreground surface verification',flush=True)
                _composer_report(ui,ui.ControlFromHandle(active),name,text)
        except Exception as e:
            print('[WhatsApp Physical Keys] alternate view diagnostic: '+type(e).__name__,flush=True)
        return 'Post-input verification failed: draft_exact='+str(draft_ok)+' header_exact='+str(header_ok)+'; no send attempted.'
    print('[WhatsApp Physical Keys] exact draft and recipient verified',flush=True)
    return None


def _paste_role(ui,gui,win,role,text,replace=False,contact=None):
    groups=_edit_groups(ui,win,role)
    print(f'[WhatsApp Search V3] {role} distinct edit rectangles={len(groups)}',flush=True)
    if len(groups)!=1: return 'No unique '+role+' edit control.'
    if role=='search' and replace and _set_search_value(ui,win,text): return None
    if role=='composer':
        if not contact: return 'Missing verified contact.'
        # The live WebView composer exposes ValuePattern but SetValue did not
        # render text. Search SetValue remains supported. Use the verified
        # keyboard path directly instead of repeating the ineffective write.
        return _type_composer_physical(ui,gui,win,contact,text)
    import pyautogui as keys
    import pyperclip as clip
    def foreground_ok():
        return _conversation_foreground(ui,gui,win,contact) if role=='composer' else _foreground(gui,win)
    def correct_chat():
        return role!='composer' or (_header(ui,win,contact) and _role_exact(ui,win,'composer',''))
    # Refresh rectangle after focus: WebView search controls can move or be
    # recreated. Only the current unique EditControl can receive keyboard input.
    def ready(stage):
        operations.check_cancelled()
        foreground=foreground_ok()
        current=_edit_groups(ui,win,role)
        focused=len(current)==1 and _focus_matches(ui,next(iter(current)))
        if not foreground or not focused:
            print(f'[WhatsApp Search V3] {stage}: foreground={foreground} focused_edit={focused} distinct_edits={len(current)} hwnd={gui.GetForegroundWindow()} target_hwnd={win.NativeWindowHandle}',flush=True)
        return foreground and focused and correct_chat()
    def acquire():
        if not foreground_ok() and not wa._wait_for_foreground(gui,win.NativeWindowHandle,timeout=8): return False
        for attempt in range(3):
            current=_edit_groups(ui,win,role)
            if len(current)!=1 or not foreground_ok(): return False
            if ready('before focus'): return True
            controls=next(iter(current.values()))
            for c in controls:
                try: c.SetFocus()
                except Exception as e: print('[WhatsApp Search V3] SetFocus: '+type(e).__name__,flush=True)
                time.sleep(.12)
                if ready('after SetFocus'): return True
            if not foreground_ok(): return False
            current=_edit_groups(ui,win,role)
            if len(current)!=1: return False
            try: next(iter(current.values()))[-1].Click()
            except Exception as e: print('[WhatsApp Search V3] edit click: '+type(e).__name__,flush=True)
            time.sleep(.2)
            if ready('after edit click'): return True
        return False
    if not acquire(): return role+' edit found but foreground/keyboard focus could not be verified.'
    old=clip.paste()
    try:
        operations.check_cancelled()
        clip.copy(text)
        # Clipboard operations can change focus. Reacquire before typing, not
        # after selecting text. Never paste when focus is on another control.
        if not ready('after clipboard copy') and not acquire(): return 'Focus changed before typing.'
        if clip.paste()!=text: return 'Clipboard changed before typing.'
        if not ready('before keyboard input'): return 'Focus changed before keyboard input.'
        operations.check_cancelled()
        if replace: keys.hotkey('ctrl','a')
        if not ready('before paste'): return 'Focus changed before paste.'
        keys.hotkey('ctrl','v'); time.sleep(.35)
        return None
    finally:
        if clip.paste()==text: clip.copy(old)

@perf.measure('condition_wait')
def _poll(fn,seconds=6):
    end=time.monotonic()+seconds
    while True:
        operations.check_cancelled()
        v=fn()
        operations.check_cancelled()
        if v: return v
        if time.monotonic()>=end: return None
        time.sleep(min(.08,max(0,end-time.monotonic())))

@perf.measure('contact_operation')
def _away_preview():
    # The automatic worker sets a context-local preview. Manual sends are unchanged.
    from core.whatsapp_auto_reply import AWAY_PREVIEW
    return AWAY_PREVIEW.get()


def _away_private_incoming(ui,win,name,preview):
    """Conservative global mode: explicit private header plus live inbound evidence.

    Notification titles alone do not identify a chat. Do not infer direction from
    screen coordinates or guess from a group title. Provider labels for incoming
    containers vary; unsupported layouts must be skipped, not sent to.
    """
    if preview is None: return True
    from core.whatsapp_auto_reply import usable
    if not usable(preview) or preview.sender!=name: return False
    ok,details=_header_details(ui,win,name)
    if not ok or not any(d.get('contact_info_exact') is True for d in details):
        print('[WhatsApp Away Guard] explicit private contact header unavailable; skipped',flush=True)
        return False
    x,y,r,b=wa._rect(win); w=r-x; h=b-y
    edits=_edit_groups(ui,win,'composer')
    if len(edits)!=1: return False
    edit_rect=next(iter(edits)); left=edit_rect[0]-w*.08
    # Explicit direction metadata, on a message container rather than text.
    inbound={'incoming message','received message','message received',_norm('message from '+name)}
    outbound={'outgoing message','sent message','message sent','message from you'}
    markers=[]
    nodes=_typed_nodes(ui,win,('GroupControl','DataItemControl','ListItemControl','TextControl'),limit=3000)
    for c,q,lab,kind in nodes:
        if kind=='TextControl' or not (left<=q[0]<q[2]<=r+2 and y+min(125,h*.23)<=q[1]<q[3]<=edit_rect[1]+2): continue
        if lab not in inbound|outbound: continue
        # Inspect the live accessible name, not solely the cached snapshot.
        actual=_norm(c.Name or '')
        if actual!=lab: return False
        markers.append((c,q,lab))
    # Require one latest visible message container (same-rectangle duplicates
    # may be exposed by the provider). If no direction metadata, stop safely.
    if not markers:
        print('[WhatsApp Away Guard] no explicit message direction metadata; skipped',flush=True)
        return False
    latest_bottom=max(q[3] for _,q,_ in markers)
    latest=[(c,q,lab) for c,q,lab in markers if q[3]==latest_bottom]
    if len({(q,lab) for _,q,lab in latest})!=1 or latest[0][2] not in inbound:
        print('[WhatsApp Away Guard] latest direction ambiguous or outgoing; skipped',flush=True)
        return False
    c,q,lab=latest[0]; want=preview.message.replace('\r\n','\n').strip()
    # Truncated notifications cannot prove an exact match.
    if not want or want.endswith(('…','...')): return False
    found=set(); count=0; stack=list(c.GetChildren())
    while stack:
        n=stack.pop(); count+=1
        if count>160: return False
        if n.ControlTypeName=='TextControl' and not n.IsOffscreen and _contains_rect(q,wa._rect(n)):
            raw=(n.Name or '').replace('\r\n','\n').strip()
            if raw==want: found.add(wa._rect(n))
        stack.extend(n.GetChildren())
    if len(found)!=1:
        print('[WhatsApp Away Guard] exact incoming preview not independently matched; skipped',flush=True)
        return False
    print('[WhatsApp Away Guard] private header and exact incoming preview verified',flush=True)
    return True


def _away_notification_match(ui,win,name,preview):
    """Match a fresh notification title to the exact live contact-info header.

    Windows notifications are incoming-event evidence. This is name-based
    matching, not independent account identity or proof of message direction.
    No full message-tree scan; never accept ambiguous previews or a generic
    chat title. Global activation explicitly discloses the remaining risk.
    """
    if preview is None: return True
    from core.whatsapp_auto_reply import usable
    if not usable(preview) or preview.sender!=name:
        print('[WhatsApp Away Guard] notification ambiguous or sender mismatch; skipped',flush=True)
        return False
    ok,details=_header_details(ui,win,name)
    if not ok or not any(d.get('contact_info_exact') is True for d in details):
        print('[WhatsApp Away Guard] exact contact-info header unavailable; skipped',flush=True)
        return False
    # The existing dispatch independently verifies unique search results,
    # composer identity, exact draft and foreground before the Send invocation.
    print('[WhatsApp Away Guard] notification sender and exact contact-info header matched',flush=True)
    return True


def _away_native_pid(hwnd):
    import win32process
    return int(win32process.GetWindowThreadProcessId(int(hwnd))[1])


def _away_input_tick():
    try:
        import win32api
        return int(win32api.GetLastInputInfo())
    except Exception:
        return None


def _capture_away_window_state(gui,ps):
    """Native snapshot only; restoration must never affect send admission."""
    try:
        foreground=int(gui.GetForegroundWindow() or 0)
        foreground_pid=_away_native_pid(foreground) if foreground else 0
        foreground_host_pid=0
        if foreground_pid:
            process=ps.Process(foreground_pid)
            if process.name().casefold()=='whatsapp.root.exe':
                foreground_host_pid=foreground_pid
            elif process.name().casefold()=='msedgewebview2.exe':
                parent=process.ppid()
                if ps.Process(parent).name().casefold()=='whatsapp.root.exe':
                    foreground_host_pid=parent
        windows={}
        def visit(hwnd,unused):
            try:
                if not (gui.IsWindowVisible(hwnd) or gui.IsIconic(hwnd)):
                    return
                pid=_away_native_pid(hwnd)
                if ps.Process(pid).name().casefold()=='whatsapp.root.exe':
                    windows[int(hwnd)]=(pid,bool(gui.IsIconic(hwnd)))
            except Exception:
                return
        gui.EnumWindows(visit,None)
        return {'foreground':foreground,'foreground_pid':foreground_pid,
                'foreground_host_pid':foreground_host_pid,'windows':windows}
    except Exception:
        return {'unavailable':True}


def _minimize_away_reply(gui, hwnd, pid, *, invoke_completed, composer_empty,
                         verified_foreground, completion_input):
    """After a verified Away Send only, minimize the actual WhatsApp host.

    An originally hidden/newly opened host need not be in the old snapshot.
    Never close WhatsApp, send keys, or hide an uncertain/partial draft.
    Windows chooses the next foreground window; do not steal another app's focus.
    """
    def finish(reason, success=False):
        try:
            print('[WhatsApp Away Window] '+reason, flush=True)
            perf.event('auto_foreground_restored' if success else 'auto_foreground_skipped')
        except Exception:
            pass
        return reason
    try:
        if not invoke_completed:
            return finish('skipped: no confirmed Send invocation')
        if not composer_empty:
            return finish('skipped: composer not verified empty; draft preserved')
        if not hwnd or not pid or not gui.IsWindow(hwnd) or _away_native_pid(hwnd)!=pid:
            return finish('skipped: verified WhatsApp window identity unavailable or changed')
        import psutil
        if psutil.Process(pid).name().casefold()!='whatsapp.root.exe':
            return finish('skipped: window is not the verified WhatsApp host')
        if not verified_foreground or int(gui.GetForegroundWindow() or 0)!=verified_foreground:
            return finish('skipped: foreground changed after Send')
        if not gui.IsWindow(verified_foreground):
            return finish('skipped: verified foreground no longer exists')
        if verified_foreground!=hwnd:
            process=psutil.Process(_away_native_pid(verified_foreground))
            if process.name().casefold()!='msedgewebview2.exe' or process.ppid()!=pid:
                return finish('skipped: foreground no longer belongs to verified WhatsApp host')
        if completion_input is None or _away_input_tick()!=completion_input:
            return finish('skipped: user input changed or could not be checked')
        if gui.IsIconic(hwnd):
            return finish('already minimized after automatic reply',True)
        if (int(gui.GetForegroundWindow() or 0)!=verified_foreground
                or not gui.IsWindow(hwnd) or _away_native_pid(hwnd)!=pid
                or _away_input_tick()!=completion_input):
            return finish('skipped: foreground, window or input changed before minimization')
        gui.ShowWindow(hwnd,6)  # SW_MINIMIZE; activates next top-level window.
        if not gui.IsIconic(hwnd):
            return finish('skipped: Windows minimization not confirmed')
        return finish('minimized after automatic reply; ready for fresh notifications',True)
    except Exception:
        return finish('skipped: Windows minimization unavailable')


def _restore_away_foreground(gui,state,hwnd,*,invoke_completed=False,
                             composer_empty=False,verified_foreground=0,
                             completion_input=None, reply_window_pid=None):
    """Restore only an auto operation's captured native window state.

    A returned Invoke is not delivery confirmation. Exact empty-composer
    evidence, unchanged foreground and no later input are all required before
    moving focus. Failure and partial drafts leave every window untouched.
    """
    if reply_window_pid is not None:
        return _minimize_away_reply(gui,hwnd,reply_window_pid,
            invoke_completed=invoke_completed,composer_empty=composer_empty,
            verified_foreground=verified_foreground,completion_input=completion_input)
    def finish(reason,restored=False):
        try:
            print('[WhatsApp Away Window] '+reason,flush=True)
            perf.event('auto_foreground_restored' if restored else 'auto_foreground_skipped')
        except Exception:
            pass  # Optional window diagnostics must not change a Send result.
        return reason
    try:
        if not invoke_completed:
            return finish('skipped: no confirmed Send invocation')
        if not composer_empty:
            return finish('skipped: composer not verified empty; draft preserved')
        if not state or state.get('unavailable'):
            return finish('skipped: original native window state unavailable')
        hwnd=int(hwnd or 0)
        original=state['windows'].get(hwnd)
        if original is None:
            return finish('skipped: WhatsApp window was not present in the original snapshot')
        pid,was_minimized=original
        if (state['foreground']==hwnd or state['foreground']==verified_foreground
                or state['foreground_host_pid']==pid):
            return finish('skipped: WhatsApp was already foreground')
        if not gui.IsWindow(hwnd) or _away_native_pid(hwnd)!=pid:
            return finish('skipped: original WhatsApp window changed')
        if int(gui.GetForegroundWindow() or 0)!=verified_foreground:
            return finish('skipped: foreground changed after Send')
        if verified_foreground!=hwnd:
            import psutil
            process=psutil.Process(_away_native_pid(verified_foreground))
            if process.name().casefold()!='msedgewebview2.exe' or process.ppid()!=pid:
                return finish('skipped: foreground no longer belongs to the captured WhatsApp window')
        if completion_input is None or _away_input_tick()!=completion_input:
            return finish('skipped: user input changed or could not be checked')
        previous=state['foreground']
        previous_valid=(previous and gui.IsWindow(previous)
                        and _away_native_pid(previous)==state['foreground_pid']
                        and gui.IsWindowVisible(previous) and not gui.IsIconic(previous))
        if previous_valid:
            if int(gui.GetForegroundWindow() or 0)!=verified_foreground or _away_input_tick()!=completion_input:
                return finish('skipped: foreground or input changed before restoration')
            gui.SetForegroundWindow(previous)
            if int(gui.GetForegroundWindow() or 0)!=previous:
                return finish('skipped: Windows did not restore the previous foreground')
            if was_minimized:
                if int(gui.GetForegroundWindow() or 0)!=previous or _away_input_tick()!=completion_input:
                    return finish('restored previous foreground; minimization skipped after foreground or input changed',True)
                gui.ShowWindow(hwnd,7)  # SW_SHOWMINNOACTIVE: preserve restored focus.
                if not gui.IsIconic(hwnd):
                    return finish('restored previous foreground; minimization not confirmed',True)
            return finish('restored previous foreground'+(' and original minimized state' if was_minimized else ''),True)
        if not was_minimized:
            return finish('skipped: previous foreground no longer available')
        if int(gui.GetForegroundWindow() or 0)!=verified_foreground or _away_input_tick()!=completion_input:
            return finish('skipped: foreground or input changed before minimization')
        gui.ShowWindow(hwnd,7)
        return finish('restored original minimized state',True) if gui.IsIconic(hwnd) else finish('skipped: minimization not confirmed')
    except Exception:
        return finish('skipped: Windows restoration unavailable')


def dispatch_name(name,message,send=False):
    def fail(reason): return outcome.failed(ACTION,reason,sent=False)
    if not isinstance(name,str) or not name.strip() or len(name)>100 or any(ch in name for ch in '\r\n\x00'):
        return fail('Provide the exact saved WhatsApp chat name.')
    name=name.strip()
    if not isinstance(message,str) or not message.strip() or len(message)>2000 or '\x00' in message:
        return fail('Provide a nonempty message of at most 2000 characters.')
    message=message.replace('\r\n','\n').rstrip('\r\n')
    if sys.platform!='win32': return fail('Windows Desktop required.')
    if not wa._LOCK.acquire(blocking=False): return fail('Another WhatsApp operation is active.')
    invoked=False
    away_window_state=None; away_hwnd=0; away_window_pid=0; invoke_completed=False
    composer_empty=False; verified_foreground=0; completion_input=None
    try:
        import uiautomation as ui, psutil as ps, win32gui as gui
        if _away_preview() is not None:
            away_window_state=_capture_away_window_state(gui,ps)
        with ui.UIAutomationInitializerInThread(), query_session():
            win=_active_window(ui,ps,gui)
            if win is None:
                operations.check_cancelled()
                os.startfile('whatsapp:')
                win=_poll(lambda:_active_window(ui,ps,gui),8)
            if win is None or not wa._wait_for_foreground(gui,win.NativeWindowHandle):
                return fail('Open WhatsApp Desktop and bring it to the foreground.')
            away_hwnd=int(win.NativeWindowHandle or 0)
            if away_window_state is not None:
                try:
                    candidate_pid=_away_native_pid(away_hwnd)
                    if ps.Process(candidate_pid).name().casefold()=='whatsapp.root.exe':
                        away_window_pid=candidate_pid
                except Exception:
                    pass  # Window cleanup must not affect the existing send path.
            error=_paste_role(ui,gui,win,'search',name,replace=True)
            if error: return fail(error)
            if not _poll(lambda:_role_exact(ui,win,'search',name),4): return fail('Search text could not be verified.')
            print('[WhatsApp Search Fix] exact search text verified',flush=True)
            rows=_poll(lambda:_rows(ui,win,name),5) or []
            # Condition-based stabilization is bounded; one fixed delay cannot
            # prove the list has settled. Recheck the full matching set below.
            previous={_runtime_id(row) for row in rows}
            settled=time.monotonic()
            while rows and time.monotonic()-settled<.2:
                operations.check_cancelled()
                time.sleep(.05)
                current=_rows(ui,win,name)
                ids={_runtime_id(row) for row in current}
                if ids!=previous:
                    return fail('Search results changed during verification; no send attempted.')
            rows=_rows(ui,win,name)
            print('[WhatsApp Name Search] exact visible result rows='+str(len(rows)),flush=True)
            if len(rows)!=1:
                return outcome.ask(ACTION,
                    'Several exact chats match; which saved chat do you mean?' if len(rows)>1 else
                    'No exact saved chat matched. What is the saved name as shown in WhatsApp?',
                    sent=False, exact_matches=len(rows))
            if not _foreground(gui,win) or not _role_exact(ui,win,'search',name): return fail('Search or foreground changed.')
            rows=_rows(ui,win,name)
            if len(rows)!=1: return fail('Search results changed; no send attempted.')
            print('[WhatsApp Row Fix] unique exact title reconstructed; selecting verified result',flush=True)
            row=rows[0]
            # Click the live identified UI element (not a stored screen coordinate).
            # SelectionItem is exposed but may only highlight, not open the chat.
            with perf.span('contact_selection'):
                operations.check_cancelled()
                row.Click(simulateMove=False,waitTime=0)
            print('[WhatsApp Row Fix] result clicked; verifying opened header',flush=True)
            if not _poll(lambda:_header(ui,win,name),8):
                _, details=_header_details(ui,win,name)
                # Header diagnostics can contain private contact/status text.
                print('[WhatsApp Header] exact title unavailable; candidate_count='+str(len(details)),flush=True)
                return fail('Exact chat header could not be verified. No draft or send attempted.')
            print('[WhatsApp Header Fix] exact conversation title verified',flush=True)
            away_preview=_away_preview()
            if away_preview is not None and not _away_notification_match(ui,win,name,away_preview):
                return fail('Away guard: notification title or contact-info header could not be matched. No message prepared or sent.')
            if not _role_exact(ui,win,'composer',''): return fail('Composer unavailable or already contains a draft. Clear it manually first; no message sent.')
            if not _header(ui,win,name): return fail('Chat header changed.')
            error=_paste_role(ui,gui,win,'composer',message,contact=name)
            if error: return fail(error)
            if not _poll(lambda:_role_exact(ui,win,'composer',message),4): return fail('Draft text could not be verified; no message sent.')
            if not send:
                return outcome.done(ACTION,draft_prepared=True,recipient_verified=True,
                                    text_verified=True,sent=False)
            if not _header(ui,win,name) or not _conversation_foreground(ui,gui,win,name): return fail('Chat or foreground changed before Send.')
            with perf.span('send_button_discovery'):
                composer,button=_send_controls(ui,win,message)
            if composer is None or button is None: return fail('Exact draft or unique accessible Send button unavailable.')
            if not _header(ui,win,name) or not _conversation_foreground(ui,gui,win,name) or not _exact(composer,message) or not _role_exact(ui,win,'composer',message): return fail('Final verification failed; no send attempted.')
            pattern=button.GetInvokePattern()
            if pattern is None: return fail('Send Invoke Pattern unavailable.')
            if not _header(ui,win,name) or not _role_exact(ui,win,'composer',message) or not _conversation_foreground(ui,gui,win,name):
                return fail('Recipient, draft or foreground changed before invoke; no send attempted.')
            if away_preview is not None and not _away_notification_match(ui,win,name,away_preview):
                return fail('Away guard: notification/contact evidence changed. No Send attempted; draft preserved.')
            if away_preview is not None and (not _header(ui,win,name) or not _role_exact(ui,win,'composer',message) or not _conversation_foreground(ui,gui,win,name)):
                return fail('Away guard: final chat or draft changed. No Send attempted.')
            print('[WhatsApp Composer Fix] verified contact and exact draft; invoking Send once',flush=True)
            operations.check_cancelled()
            verified_foreground=int(gui.GetForegroundWindow() or 0)
            invoked=True
            with perf.span('send_invocation'):
                pattern.Invoke()
            invoke_completed=True
            if away_window_state is not None:
                completion_input=_away_input_tick()
            composer_empty=bool(_poll(lambda:_exact(composer,''),1))
            return outcome.unverified(ACTION,'Send invoked once in the exact named chat; check WhatsApp for delivery.',sent='unknown',send_invoked=True,composer_empty=composer_empty,delivery_verified=False)
    except operations.OperationCancelled:
        if invoked:
            return outcome.unverified(ACTION,'Cancelled after Send may have been invoked. Inspect chat before retrying.',sent='unknown',cancelled=True)
        return outcome.failed(ACTION,'Operation cancelled before Send; any partial draft was preserved.',sent=False,cancelled=True)
    except Exception as exc:
        if isinstance(exc,QueryUnavailable):
            record_query_failure(exc,stage='named_dispatch')
        print('[WhatsApp Name Search] '+type(exc).__name__,flush=True)
        return outcome.unverified(ACTION,'Send may have been invoked; check chat before retrying.' if invoked else 'UI operation stopped before Send. Check WhatsApp.',sent='unknown' if invoked else False)
    finally:
        try:
            if away_window_state is not None:
                _restore_away_foreground(gui,away_window_state,away_hwnd,
                    invoke_completed=invoke_completed,composer_empty=composer_empty,
                    verified_foreground=verified_foreground,completion_input=completion_input,
                    reply_window_pid=away_window_pid)
        finally:
            wa._LOCK.release()
