#!/usr/bin/env python3
"""
Sincronitzacio permanent de tasques amb Google Calendar (sense connectar res al navegador).

Les tasques que tenen una etiqueta de GCAL_SYNC_RULES (p. ex. "familiar", "cotxe")
es publiquen al calendari de Google corresponent. Si la tasca canvia, s'actualitza
l'esdeveniment; si se li treu l'etiqueta, perd la data o s'esborra, l'esdeveniment
s'esborra. Pensat per executar-se cada ~10 min des de reminders.yml.

Tambe en sentit contrari (nomes per als esdeveniments creats per Tasques):
  - Si a Google es canvia el titol, la descripcio, la data o l'hora, s'actualitza la tasca.
    Si la tasca tambe ha canviat des de l'ultima sincronitzacio, mana el canvi mes recent
    (camp `updatedAt` de la tasca contra `updated` de l'esdeveniment).
  - Si a Google s'esborra l'esdeveniment, es treu l'etiqueta corresponent de la tasca
    (la tasca no s'esborra).
  - Els esdeveniments creats directament a Google NO es converteixen en tasques.

Fa servir el COMPTE DE SERVEI de Firebase (secret FIREBASE_SERVICE_ACCOUNT), que no
caduca mai. Requisits (una sola vegada):
  1. Google Cloud (projecte tasques-app) -> activar "Google Calendar API".
  2. Google Calendar -> configuracio de cada calendari (Familiar, Cotxe) ->
     "Comparteix amb persones concretes" -> afegir l'adreca client_email del compte
     de servei (l'script la mostra a cada execucio) amb el permis
     "Fer canvis als esdeveniments".

Estat: col.leccio `gcalSync/{taskId}` = {taskId, events: {tag: {id, hash, updated}}, updatedAt}
i `gcalSyncMeta/pull` = {calendarId: ISO de l'ultima lectura}.
Nomes les escriu aquest script (Admin SDK); el client no les llegeix.

Series recurrents (`seriesId`, un document per ocurrencia): nomes es publiquen les ocurrencies
dels propers SERIES_WINDOW_DAYS dies (finestra mobil: cada dia n'entren de noves). Les que ja
s'han publicat i passen a ser del passat es conserven al calendari.

Opcions: --dry-run (no escriu ni a Calendar ni a Firestore).
"""
import os, sys, json, hashlib, html, re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DRY_RUN = "--dry-run" in sys.argv
CAL_SCOPE = "https://www.googleapis.com/auth/calendar.events"
API = "https://www.googleapis.com/calendar/v3/calendars"
TZ = ZoneInfo("Europe/Madrid")
FIRST_PULL_DAYS = 7          # primera lectura: canvis dels ultims 7 dies
PULL_MARGIN = timedelta(minutes=5)
SERIES_WINDOW_DAYS = 60     # series recurrents: ocurrencies dels propers 2 mesos
MAX_CREATES_PER_RUN = 150   # la resta, a la seguent execucio (evita limits de l'API)
_TODAY = None                # data d'avui (Europe/Madrid); la fixa run()


def today():
    return _TODAY or datetime.now(TZ).date().isoformat()

# Ha de coincidir amb GCAL_SYNC_RULES / FAMILY_CALENDAR_ID / COTXE_CALENDAR_ID d'index.html
FAMILY_CALENDAR_ID = "family01692891853073540554@group.calendar.google.com"
COTXE_CALENDAR_ID = "791b13f27d24060543bff34e7a35da258414f5f4796c806c9e12544edf946a0a@group.calendar.google.com"
GCAL_SYNC_RULES = [
    {"tag": "familiar", "calendarId": FAMILY_CALENDAR_ID},
    {"tag": "cotxe", "calendarId": COTXE_CALENDAR_ID},
]
GCAL_SYNC_TAGS = [r["tag"] for r in GCAL_SYNC_RULES]


# ─── Logica pura (replica de taskToGcalEvent d'index.html) ────────────────────
def task_to_event(task):
    body = {"summary": task.get("title") or "(sense títol)",
            "description": task.get("description") or ""}
    if task.get("seriesId"):
        # Ocurrencia d'una serie: la data es endDate (startDate es l'inici de la serie)
        sd = ed = task.get("endDate")
    else:
        sd = task.get("startDate") or task.get("endDate")
        ed = task.get("endDate") or task.get("startDate")
    st0, et0 = task.get("startTime"), task.get("endTime")
    if st0 or et0:
        st = st0 or et0
        et = et0 or st0
        body["start"] = {"dateTime": f"{sd}T{st}:00", "timeZone": "Europe/Madrid"}
        body["end"] = {"dateTime": f"{ed}T{et}:00", "timeZone": "Europe/Madrid"}
    else:
        # Tot el dia: Google exigeix que end.date sigui l'endema del darrer dia.
        end_plus = date.fromisoformat(ed) + timedelta(days=1)
        body["start"] = {"date": sd}
        body["end"] = {"date": end_plus.isoformat()}
    return body


def event_hash(body):
    return hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def wanted_tags(task, published=()):
    """Etiquetes de GCAL_SYNC_RULES que la tasca hauria de tenir publicades ara.
    published: etiquetes que ja te publicades (per conservar les ocurrencies passades)."""
    if not task:
        return set()
    tags = task.get("tags") or []
    want = {r["tag"] for r in GCAL_SYNC_RULES if r["tag"] in tags}
    if task.get("seriesId"):
        d = task.get("endDate")
        if not d:
            return set()
        t = today()
        limit = (date.fromisoformat(t) + timedelta(days=SERIES_WINDOW_DAYS)).isoformat()
        if d > limit:
            return set()
        if d < t:
            return want & set(published)
        return want
    if not (task.get("startDate") or task.get("endDate")):
        return set()
    return want


def plan_task(task, state_events):
    """Retorna una llista d'accions per a una tasca.
    task: dict o None (esborrada). state_events: {tag: {id, hash}} ja publicats.
    Accions: ('upsert', tag, eventId|None, body, hash) / ('delete', tag, eventId)."""
    actions = []
    want = wanted_tags(task, published=[k for k, v in state_events.items() if v and v.get("id")])
    body = task_to_event(task) if want else None
    h = event_hash(body) if body else None
    for rule in GCAL_SYNC_RULES:
        tag = rule["tag"]
        cur = state_events.get(tag)
        if tag in want:
            if not cur or cur.get("hash") != h:
                actions.append(("upsert", tag, cur.get("id") if cur else None, body, h))
        elif cur and cur.get("id"):
            actions.append(("delete", tag, cur["id"]))
    return actions


# ─── Logica pura: Google -> tasca ─────────────────────────────────────────────
def html_to_text(s):
    """Google Calendar desa la descripcio com a HTML quan s'edita des del web."""
    if not s or "<" not in s:
        return s or ""
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li)>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip("\n")


def _local(dt_str):
    d = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    d = d.astimezone(TZ)
    return d.strftime("%Y-%m-%d"), d.strftime("%H:%M")


def event_to_patch(ev, task):
    """Camps de la tasca que cal canviar perque coincideixi amb l'esdeveniment de Google.
    Respecta la forma de la tasca (p. ex. si nomes tenia data de fi, no hi posa inici)."""
    new = {}
    summary = ev.get("summary")
    if summary and not (summary == "(sense títol)" and not task.get("title")):
        new["title"] = summary
    desc = html_to_text(ev.get("description") or "")
    if desc.strip() != (task.get("description") or "").strip():
        new["description"] = desc
    s, e = ev.get("start") or {}, ev.get("end") or {}
    if s.get("date"):
        sd = s["date"]
        ed = (date.fromisoformat(e.get("date") or sd) - timedelta(days=1)).isoformat()
        if ed < sd:
            ed = sd
        new["startTime"] = ""
        new["endTime"] = ""
    elif s.get("dateTime"):
        sd, st = _local(s["dateTime"])
        ed, et = _local(e.get("dateTime") or s["dateTime"])
        if task.get("startTime") or st != et or not task.get("endTime"):
            new["startTime"] = st
        if task.get("endTime") or et != st:
            new["endTime"] = et
    else:
        return {k: v for k, v in new.items() if (task.get(k) or "") != (v or "")}
    new["endDate"] = ed
    if task.get("seriesId"):
        pass                                  # serie: nomes es mou la data de l'ocurrencia
    elif task.get("startDate") or sd != ed:
        new["startDate"] = sd
    return {k: v for k, v in new.items() if (task.get(k) or "") != (v or "")}


def _ts(v):
    """Firestore datetime / ISO -> datetime UTC (o None)."""
    if v is None:
        return None
    if isinstance(v, str):
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return None


def task_wins(task, state_entry, ev):
    """Conflicte: la tasca ha canviat des de l'ultima sincronitzacio i es mes recent."""
    if not task or not state_entry.get("hash"):
        return False
    want = wanted_tags(task, published=GCAL_SYNC_TAGS)
    if not want or event_hash(task_to_event(task)) == state_entry["hash"]:
        return False
    tu, eu = _ts(task.get("updatedAt")), _ts(ev.get("updated"))
    return bool(tu and eu and tu > eu)


# ─── Google Calendar ─────────────────────────────────────────────────────────
class CalendarError(Exception):
    pass


class Calendar:
    def __init__(self, session):
        self.s = session

    def upsert(self, calendar_id, event_id, body):
        base = f"{API}/{requests_quote(calendar_id)}/events"
        if event_id:
            r = self.s.patch(f"{base}/{event_id}", json=body)
            if r.status_code in (404, 410):   # esborrat a ma a Google: el tornem a crear
                event_id = None
            elif r.ok:
                j = r.json()
                return j["id"], j.get("updated")
            else:
                raise CalendarError(f"PATCH {r.status_code}: {r.text[:300]}")
        r = self.s.post(base, json=body)
        if not r.ok:
            raise CalendarError(f"POST {r.status_code}: {r.text[:300]}")
        j = r.json()
        return j["id"], j.get("updated")

    def delete(self, calendar_id, event_id):
        r = self.s.delete(f"{API}/{requests_quote(calendar_id)}/events/{event_id}")
        if not r.ok and r.status_code not in (404, 410):
            raise CalendarError(f"DELETE {r.status_code}: {r.text[:300]}")

    def list_changed(self, calendar_id, updated_min):
        """Esdeveniments modificats (o esborrats) des de updated_min (ISO)."""
        items, token = [], None
        while True:
            params = {"updatedMin": updated_min, "showDeleted": "true", "maxResults": "2500"}
            if token:
                params["pageToken"] = token
            r = self.s.get(f"{API}/{requests_quote(calendar_id)}/events", params=params)
            if not r.ok:
                raise CalendarError(f"LIST {r.status_code}: {r.text[:300]}")
            j = r.json()
            items += j.get("items", [])
            token = j.get("nextPageToken")
            if not token:
                return items


def requests_quote(s):
    from urllib.parse import quote
    return quote(s, safe="")


# ─── Execucio ────────────────────────────────────────────────────────────────
def load_sa_info():
    env = os.environ.get("FIREBASE_SERVICE_ACCOUNT")
    if env:
        return json.loads(env)
    with open(os.path.join(HERE, "service-account.json"), encoding="utf-8") as f:
        return json.load(f)


def init(sa_info):
    import firebase_admin
    from firebase_admin import credentials, firestore
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(sa_info))
    db = firestore.client()
    creds = service_account.Credentials.from_service_account_info(sa_info, scopes=[CAL_SCOPE])
    return db, Calendar(AuthorizedSession(creds))


def pull_from_google(db, cal, tasks, state, dirty, now):
    """Aplica a les tasques els canvis fets a Google. Modifica tasks/state en memoria i
    escriu les tasques a Firestore; l'estat el desa run(). Retorna el nombre d'errors."""
    errors = 0
    meta_ref = db.collection("gcalSyncMeta").document("pull")
    meta_snap = meta_ref.get()
    meta = (meta_snap.to_dict() if meta_snap.exists else None) or {}
    by_event = {}
    for tid, evs in state.items():
        for tag, info in evs.items():
            if info and info.get("id"):
                by_event[(tag, info["id"])] = tid
    new_meta = dict(meta)
    for rule in GCAL_SYNC_RULES:
        tag, cid = rule["tag"], rule["calendarId"]
        last = _ts(meta.get(cid))
        since = (last - PULL_MARGIN) if last else (now - timedelta(days=FIRST_PULL_DAYS))
        try:
            items = cal.list_changed(cid, since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        except CalendarError as e:
            print(f"  ERROR llegint [{tag}]: {e}")
            errors += 1
            continue
        new_meta[cid] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        for ev in items:
            tid = by_event.get((tag, ev.get("id")))
            if not tid:
                continue                      # no l'ha creat Tasques
            entry = state[tid].get(tag) or {}
            if entry.get("updated") and ev.get("updated") and ev["updated"] <= entry["updated"]:
                continue                      # cap canvi des de la nostra ultima escriptura
            task = tasks.get(tid)
            if task is None:
                continue                      # tasca esborrada: ho resol la fase de pujada
            title = task.get("title", "")
            if ev.get("status") == "cancelled":
                print(f"  Esborrat a Google [{tag}] {title} ({tid}): es treu l'etiqueta")
                task["tags"] = [t for t in (task.get("tags") or []) if t != tag]
                state[tid].pop(tag, None)
                dirty.add(tid)
                if not DRY_RUN:
                    db.collection("tasks").document(tid).update({"tags": task["tags"]})
                continue
            if task_wins(task, entry, ev):
                print(f"  Conflicte [{tag}] {title} ({tid}): mana la tasca (mes recent)")
                continue
            patch = event_to_patch(ev, task)
            if patch:
                print(f"  Canviat a Google [{tag}] {title} ({tid}): {', '.join(sorted(patch))}")
                task.update(patch)
                if not DRY_RUN:
                    db.collection("tasks").document(tid).update(patch)
            new_hash = event_hash(task_to_event(task)) if wanted_tags(task, published=[tag]) else entry.get("hash")
            state[tid][tag] = {"id": ev["id"], "hash": new_hash, "updated": ev.get("updated")}
            dirty.add(tid)
    if not DRY_RUN and new_meta != meta:
        meta_ref.set(new_meta)
    return errors


def run(db, cal, server_timestamp=None, delete_field=None, now=None):
    """Sincronitza en tots dos sentits. Retorna el nombre d'errors."""
    global _TODAY
    now = now or datetime.now(timezone.utc)
    _TODAY = now.astimezone(TZ).date().isoformat()
    from_tag = {r["tag"]: r["calendarId"] for r in GCAL_SYNC_RULES}

    # 1) Tasques amb alguna etiqueta sincronitzable
    tasks = {}
    q = db.collection("tasks").where("tags", "array_contains_any", list(from_tag))
    for d in q.stream():
        tasks[d.id] = d.to_dict()

    # 2) Estat publicat
    state = {d.id: (d.to_dict() or {}).get("events", {}) for d in db.collection("gcalSync").stream()}

    # 3) Adopta els esdeveniments que va crear l'app des del navegador (gcalSyncEventIds)
    for tid, t in tasks.items():
        if tid not in state and t.get("gcalSyncEventIds") and not t.get("seriesId"):
            state[tid] = {tag: {"id": eid, "hash": None}
                          for tag, eid in t["gcalSyncEventIds"].items() if tag in from_tag and eid}

    # 4) Tasques publicades que ja no surten a la consulta: llegeix-les (pot ser que s'hagin esborrat)
    for tid in state:
        if tid not in tasks:
            snap = db.collection("tasks").document(tid).get()
            tasks[tid] = snap.to_dict() if snap.exists else None

    errors = 0
    changes = 0
    dirty = set()
    creates = deferred = 0
    errors += pull_from_google(db, cal, tasks, state, dirty, now)
    if dirty:
        changes += len(dirty)

    # 5) Tasques -> Google
    for tid, task in tasks.items():
        events = dict(state.get(tid, {}))
        acts = plan_task(task, events)
        if not acts and tid not in dirty:
            continue
        title = (task or {}).get("title", "(esborrada)")
        for a in acts:
            tag = a[1]
            try:
                if a[0] == "upsert":
                    _, _, eid, body, h = a
                    if not eid:
                        if creates >= MAX_CREATES_PER_RUN:
                            deferred += 1
                            continue
                        creates += 1
                    print(f"  {'Actualitza' if eid else 'Crea'} [{tag}] {title} ({tid})")
                    new_id, upd = eid or "dry-run", None
                    if not DRY_RUN:
                        new_id, upd = cal.upsert(from_tag[tag], eid, body)
                    events[tag] = {"id": new_id, "hash": h, "updated": upd}
                else:
                    _, _, eid = a
                    print(f"  Esborra [{tag}] {title} ({tid})")
                    if not DRY_RUN:
                        cal.delete(from_tag[tag], eid)
                    events.pop(tag, None)
                changes += 1
            except CalendarError as e:
                errors += 1
                print(f"  ERROR [{tag}] {title} ({tid}): {e}")
                if "403" in str(e)[:12] or "404" in str(e)[:12]:
                    print("    -> Comprova que la Google Calendar API esta activada i que el calendari"
                          " esta compartit amb el compte de servei (Fer canvis als esdeveniments).")
        if DRY_RUN:
            continue
        ref = db.collection("gcalSync").document(tid)
        if events:
            doc = {"taskId": tid, "events": events}
            if server_timestamp is not None:
                doc["updatedAt"] = server_timestamp
            ref.set(doc)
        elif tid in state:
            ref.delete()
        # Neteja el camp antic que escrivia el client
        if task is not None and task.get("gcalSyncEventIds") and delete_field is not None:
            db.collection("tasks").document(tid).update({"gcalSyncEventIds": delete_field})

    if deferred:
        print(f"  {deferred} esdeveniments nous queden per a la seguent execucio (limit {MAX_CREATES_PER_RUN}).")
    print(f"Google Calendar: {changes} canvis, {errors} errors{' (dry-run)' if DRY_RUN else ''}.")
    return errors


def main():
    sa = load_sa_info()
    print(f"Compte de servei: {sa.get('client_email')}")
    db, cal = init(sa)
    from firebase_admin import firestore
    errors = run(db, cal, firestore.SERVER_TIMESTAMP, firestore.DELETE_FIELD)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
