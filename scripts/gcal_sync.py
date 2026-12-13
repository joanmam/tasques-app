#!/usr/bin/env python3
"""
Exportacio permanent de tasques a Google Calendar (sense connectar res al navegador).

Les tasques que tenen una etiqueta de GCAL_SYNC_RULES (p. ex. "familiar", "cotxe")
es publiquen al calendari de Google corresponent. Si la tasca canvia, s'actualitza
l'esdeveniment; si se li treu l'etiqueta, perd la data o s'esborra, l'esdeveniment
s'esborra. Pensat per executar-se cada ~10 min des de reminders.yml.

Fa servir el COMPTE DE SERVEI de Firebase (secret FIREBASE_SERVICE_ACCOUNT), que no
caduca mai. Requisits (una sola vegada):
  1. Google Cloud (projecte tasques-app) -> activar "Google Calendar API".
  2. Google Calendar -> configuracio de cada calendari (Familiar, Cotxe) ->
     "Comparteix amb persones concretes" -> afegir l'adreca client_email del compte
     de servei (l'script la mostra a cada execucio) amb el permis
     "Fer canvis als esdeveniments".

Estat: col.leccio `gcalSync/{taskId}` = {taskId, events: {tag: {id, hash}}, updatedAt}.
Nomes l'escriu aquest script (Admin SDK); el client no la llegeix.

Igual que feia l'app: les tasques de series recurrents (amb `seriesId`) NO es publiquen.

Opcions: --dry-run (no escriu ni a Calendar ni a Firestore).
"""
import os, sys, json, hashlib
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DRY_RUN = "--dry-run" in sys.argv
CAL_SCOPE = "https://www.googleapis.com/auth/calendar.events"
API = "https://www.googleapis.com/calendar/v3/calendars"

# Ha de coincidir amb GCAL_SYNC_RULES / FAMILY_CALENDAR_ID / COTXE_CALENDAR_ID d'index.html
FAMILY_CALENDAR_ID = "family01692891853073540554@group.calendar.google.com"
COTXE_CALENDAR_ID = "791b13f27d24060543bff34e7a35da258414f5f4796c806c9e12544edf946a0a@group.calendar.google.com"
GCAL_SYNC_RULES = [
    {"tag": "familiar", "calendarId": FAMILY_CALENDAR_ID},
    {"tag": "cotxe", "calendarId": COTXE_CALENDAR_ID},
]


# ─── Logica pura (replica de taskToGcalEvent d'index.html) ────────────────────
def task_to_event(task):
    body = {"summary": task.get("title") or "(sense títol)",
            "description": task.get("description") or ""}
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


def wanted_tags(task):
    """Etiquetes de GCAL_SYNC_RULES que la tasca hauria de tenir publicades ara."""
    if not task or task.get("seriesId"):
        return set()
    if not (task.get("startDate") or task.get("endDate")):
        return set()
    tags = task.get("tags") or []
    return {r["tag"] for r in GCAL_SYNC_RULES if r["tag"] in tags}


def plan_task(task, state_events):
    """Retorna una llista d'accions per a una tasca.
    task: dict o None (esborrada). state_events: {tag: {id, hash}} ja publicats.
    Accions: ('upsert', tag, eventId|None, body, hash) / ('delete', tag, eventId)."""
    actions = []
    want = wanted_tags(task)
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
                return r.json()["id"]
            else:
                raise CalendarError(f"PATCH {r.status_code}: {r.text[:300]}")
        r = self.s.post(base, json=body)
        if not r.ok:
            raise CalendarError(f"POST {r.status_code}: {r.text[:300]}")
        return r.json()["id"]

    def delete(self, calendar_id, event_id):
        r = self.s.delete(f"{API}/{requests_quote(calendar_id)}/events/{event_id}")
        if not r.ok and r.status_code not in (404, 410):
            raise CalendarError(f"DELETE {r.status_code}: {r.text[:300]}")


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


def run(db, cal, server_timestamp=None, delete_field=None):
    """Sincronitza. Retorna el nombre d'errors."""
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
    for tid, task in tasks.items():
        events = dict(state.get(tid, {}))
        acts = plan_task(task, events)
        if not acts:
            continue
        title = (task or {}).get("title", "(esborrada)")
        for a in acts:
            tag = a[1]
            try:
                if a[0] == "upsert":
                    _, _, eid, body, h = a
                    print(f"  {'Actualitza' if eid else 'Crea'} [{tag}] {title} ({tid})")
                    new_id = eid or "dry-run"
                    if not DRY_RUN:
                        new_id = cal.upsert(from_tag[tag], eid, body)
                    events[tag] = {"id": new_id, "hash": h}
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
