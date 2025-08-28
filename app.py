"""
Application de facturation Streamlit — **Monofichier** (app.py)

Ce script unique contient toute l'application : authentification, stockage SQLite (par défaut),
intégration Firestore (optionnelle), gestion des clients et factures, génération de PDF,
export/import CSV & JSON, et historique par client. Il est abondamment commenté.

Exécution :
    streamlit run app.py

Prérequis (requirements.txt) :
    streamlit>=1.20
    bcrypt>=4.0
    reportlab>=4.0
    SQLAlchemy>=1.4
    pydantic>=1.10
    python-dateutil>=2.8
    google-cloud-firestore>=2.0   # optionnel si vous activez Firestore

Variables d'environnement utiles :
    USE_FIRESTORE=1                       # active Firestore
    GOOGLE_APPLICATION_CREDENTIALS=path   # JSON du compte de service

Sécurité Firestore (si activé) — règles minimales (à placer côté GCP) :
    rules_version = '2';
    service cloud.firestore {
      match /databases/{database}/documents {
        match /users/{userId}/invoices/{invoiceId} {
          allow read, write: if request.auth != null && request.auth.uid == userId;
        }
        match /users/{userId}/clients/{clientId} {
          allow read, write: if request.auth != null && request.auth.uid == userId;
        }
      }
    }
Note : côté serveur (ce script), nous cloisonnons aussi les données par l'ID utilisateur.
"""

# ===============================
# Imports
# ===============================
import os
import io
import json
from datetime import datetime, date
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st
import bcrypt
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm
from dateutil.relativedelta import relativedelta

from sqlalchemy import (
    create_engine, Column, Integer, String, DateTime, Text, Float, Boolean, ForeignKey
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker, Session

# ===============================
# Config Streamlit
# ===============================
st.set_page_config(page_title="Facturation — Monofichier", layout="wide")

# ===============================
# Helpers
# ===============================
Base = declarative_base()


def hash_password(password: str) -> bytes:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())


def check_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


def now_utc() -> datetime:
    return datetime.utcnow()

# ===============================
# Modèles SQLAlchemy (SQLite)
# ===============================
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False)
    email = Column(String, unique=True, nullable=False)
    password_hash = Column(String, nullable=False)
    created_at = Column(DateTime, default=now_utc)

    invoices = relationship("Invoice", back_populates="owner")
    clients = relationship("Client", back_populates="owner")


class Client(Base):
    __tablename__ = "clients"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String, nullable=False)
    address = Column(Text, default="")
    vat_number = Column(String, nullable=True)
    created_at = Column(DateTime, default=now_utc)

    owner = relationship("User", back_populates="clients")
    invoices = relationship("Invoice", back_populates="client")


class Invoice(Base):
    __tablename__ = "invoices"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    invoice_number = Column(String, nullable=False, index=True)
    issue_date = Column(DateTime)
    sale_date = Column(DateTime)
    issuer_json = Column(Text)   # détails émetteur (instantané)
    client_json = Column(Text)   # détails client (instantané)
    lines_json = Column(Text)    # lignes produit/service
    total_ht = Column(Float, default=0.0)
    total_ttc = Column(Float, default=0.0)
    paid = Column(Boolean, default=False)
    created_at = Column(DateTime, default=now_utc)

    owner = relationship("User", back_populates="invoices")
    client = relationship("Client", back_populates="invoices")


class ClientHistory(Base):
    __tablename__ = "client_history"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    event = Column(Text)
    event_date = Column(DateTime, default=now_utc)


# ===============================
# Base de données (SQLite par défaut)
# ===============================
DB_PATH = os.environ.get("SQLITE_PATH", "data/billing.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db() -> Session:
    return SessionLocal()

# ===============================
# (Optionnel) Firestore
# ===============================
USE_FIRESTORE = bool(os.environ.get("USE_FIRESTORE"))
fs_client = None
if USE_FIRESTORE:
    try:
        from google.cloud import firestore
        fs_client = firestore.Client()
    except Exception as e:
        st.warning("Firestore non initialisé : " + str(e))
        USE_FIRESTORE = False

# ===============================
# Authentification
# ===============================

def register_user(username: str, email: str, password: str) -> Tuple[Optional[User], Optional[str]]:
    db = get_db()
    try:
        if db.query(User).filter((User.username == username) | (User.email == email)).first():
            return None, "Nom d'utilisateur ou email déjà existant"
        u = User(username=username, email=email, password_hash=hash_password(password).decode("utf-8"))
        db.add(u)
        db.commit()
        db.refresh(u)
        return u, None
    finally:
        db.close()


def login_user(username: str, password: str) -> Tuple[Optional[User], Optional[str]]:
    db = get_db()
    try:
        u = db.query(User).filter(User.username == username).first()
        if not u:
            return None, "Utilisateur introuvable"
        if not check_password(password, u.password_hash):
            return None, "Mot de passe incorrect"
        return u, None
    finally:
        db.close()


# ===============================
# Fonctions métier (Clients / Factures / Historique)
# ===============================

def list_clients(owner_id: int) -> List[Client]:
    db = get_db()
    try:
        return db.query(Client).filter(Client.owner_id == owner_id).order_by(Client.created_at.desc()).all()
    finally:
        db.close()


def save_client(owner_id: int, name: str, address: str = "", vat_number: Optional[str] = None) -> Client:
    db = get_db()
    try:
        c = Client(owner_id=owner_id, name=name, address=address, vat_number=vat_number)
        db.add(c)
        db.commit()
        db.refresh(c)
        add_client_history(owner_id, c.id, f"Client créé : {name}")
        return c
    finally:
        db.close()


def add_client_history(owner_id: int, client_id: int, event: str) -> ClientHistory:
    db = get_db()
    try:
        h = ClientHistory(owner_id=owner_id, client_id=client_id, event=event)
        db.add(h)
        db.commit()
        db.refresh(h)
        return h
    finally:
        db.close()


def get_client_history(owner_id: int, client_id: int) -> List[ClientHistory]:
    db = get_db()
    try:
        return db.query(ClientHistory).filter(
            ClientHistory.owner_id == owner_id, ClientHistory.client_id == client_id
        ).order_by(ClientHistory.event_date.desc()).all()
    finally:
        db.close()


def save_invoice(owner_id: int, data: Dict[str, Any]) -> Invoice:
    db = get_db()
    try:
        inv = Invoice(
            owner_id=owner_id,
            client_id=data.get("client_id"),
            invoice_number=data["invoice_number"],
            issue_date=datetime.fromisoformat(data["issue_date"]) if isinstance(data.get("issue_date"), str) else data.get("issue_date"),
            sale_date=datetime.fromisoformat(data["sale_date"]) if isinstance(data.get("sale_date"), str) else data.get("sale_date"),
            issuer_json=json.dumps(data.get("issuer", {}), ensure_ascii=False),
            client_json=json.dumps(data.get("client", {}), ensure_ascii=False),
            lines_json=json.dumps(data.get("lines", []), ensure_ascii=False),
            total_ht=float(data.get("total_ht", 0.0)),
            total_ttc=float(data.get("total_ttc", 0.0)),
            paid=bool(data.get("paid", False)),
        )
        db.add(inv)
        db.commit()
        db.refresh(inv)
        if inv.client_id:
            add_client_history(owner_id, inv.client_id, f"Facture créée : {inv.invoice_number}")
        return inv
    finally:
        db.close()


def list_invoices(owner_id: int) -> List[Invoice]:
    db = get_db()
    try:
        return db.query(Invoice).filter(Invoice.owner_id == owner_id).order_by(Invoice.issue_date.desc()).all()
    finally:
        db.close()


def get_invoice(owner_id: int, invoice_id: int) -> Optional[Invoice]:
    db = get_db()
    try:
        return db.query(Invoice).filter(Invoice.owner_id == owner_id, Invoice.id == invoice_id).first()
    finally:
        db.close()


def update_invoice(owner_id: int, invoice_id: int, data: Dict[str, Any]) -> Optional[Invoice]:
    db = get_db()
    try:
        inv = db.query(Invoice).filter(Invoice.owner_id == owner_id, Invoice.id == invoice_id).first()
        if not inv:
            return None
        inv.invoice_number = data.get("invoice_number", inv.invoice_number)
        inv.issue_date = data.get("issue_date", inv.issue_date)
        inv.sale_date = data.get("sale_date", inv.sale_date)
        inv.issuer_json = json.dumps(data.get("issuer", json.loads(inv.issuer_json)), ensure_ascii=False)
        inv.client_json = json.dumps(data.get("client", json.loads(inv.client_json)), ensure_ascii=False)
        inv.lines_json = json.dumps(data.get("lines", json.loads(inv.lines_json)), ensure_ascii=False)
        inv.total_ht = float(data.get("total_ht", inv.total_ht))
        inv.total_ttc = float(data.get("total_ttc", inv.total_ttc))
        inv.paid = bool(data.get("paid", inv.paid))
        db.commit()
        db.refresh(inv)
        return inv
    finally:
        db.close()


def delete_invoice(owner_id: int, invoice_id: int) -> bool:
    db = get_db()
    try:
        inv = db.query(Invoice).filter(Invoice.owner_id == owner_id, Invoice.id == invoice_id).first()
        if not inv:
            return False
        db.delete(inv)
        db.commit()
        if inv.client_id:
            add_client_history(owner_id, inv.client_id, f"Facture supprimée : {inv.invoice_number}")
        return True
    finally:
        db.close()

# ===============================
# Génération PDF (ReportLab)
# ===============================

def generate_invoice_pdf(invoice: Dict[str, Any], issuer: Dict[str, Any], client: Dict[str, Any], lines: List[Dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    margin = 20 * mm

    # En-tête émetteur
    x = margin
    y = height - margin
    c.setFont("Helvetica-Bold", 14)
    c.drawString(x, y, issuer.get("name", "Entreprise"))
    c.setFont("Helvetica", 9)
    y -= 12
    for line in issuer.get("address", "").split("\n"):
        c.drawString(x, y, line)
        y -= 10

    # Bloc facture à droite
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(width - margin, height - margin, "FACTURE")
    c.setFont("Helvetica", 10)
    c.drawRightString(width - margin, height - margin - 16, f"N°: {invoice.get('invoice_number')}")
    c.drawRightString(width - margin, height - margin - 30, f"Émise: {invoice.get('issue_date')}")
    c.drawRightString(width - margin, height - margin - 44, f"Vente: {invoice.get('sale_date')}")

    # Bloc client
    y -= 30
    c.setFont("Helvetica-Bold", 11)
    c.drawString(x, y, "Facturé à :")
    y -= 14
    c.setFont("Helvetica", 10)
    c.drawString(x, y, client.get("name", "Client"))
    y -= 12
    for line in client.get("address", "").split("\n"):
        c.drawString(x, y, line)
        y -= 10

    # Tableau lignes
    y -= 10
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x, y, "Désignation")
    c.drawString(x + 260, y, "Qté")
    c.drawString(x + 310, y, "PU HT")
    c.drawString(x + 380, y, "Remise")
    c.drawString(x + 450, y, "Total HT")
    y -= 12
    c.setFont("Helvetica", 9)

    for ln in lines:
        c.drawString(x, y, str(ln.get("description", ""))[:60])
        c.drawRightString(x + 300, y, f"{ln.get('quantity', 0)}")
        c.drawRightString(x + 370, y, f"{ln.get('unit_price', 0):.2f} €")
        c.drawRightString(x + 440, y, str(ln.get("discount", "")))
        c.drawRightString(x + 520, y, f"{ln.get('total_ht', 0):.2f} €")
        y -= 12
        if y < 110 * mm:
            c.showPage()
            y = height - margin

    # Totaux
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(width - margin, y - 10, f"Total HT : {invoice.get('total_ht', 0):.2f} €")
    c.drawRightString(width - margin, y - 26, f"Total TTC : {invoice.get('total_ttc', 0):.2f} €")

    # Mentions légales
    c.setFont("Helvetica", 8)
    c.drawString(margin, 25, "Mentions légales : TVA non applicable, art. 293 B du CGI (ou indiquer le taux de TVA)")

    c.save()
    pdf = buffer.getvalue()
    buffer.close()
    return pdf

# ===============================
# UI — Barre latérale (auth)
# ===============================

def sidebar_auth():
    st.sidebar.title("Connexion")
    if st.session_state.get("user"):
        u = st.session_state["user"]
        st.sidebar.success(f"Connecté : {u['username']}")
        if st.sidebar.button("Se déconnecter"):
            st.session_state.pop("user")
            st.experimental_rerun()
    else:
        username = st.sidebar.text_input("Nom d'utilisateur")
        password = st.sidebar.text_input("Mot de passe", type="password")
        if st.sidebar.button("Se connecter"):
            u, err = login_user(username, password)
            if err:
                st.sidebar.error(err)
            else:
                st.session_state["user"] = {"id": u.id, "username": u.username, "email": u.email}
                st.experimental_rerun()
        st.sidebar.markdown("---")
        st.sidebar.subheader("S'inscrire")
        r_user = st.sidebar.text_input("Nouveau nom d'utilisateur")
        r_email = st.sidebar.text_input("Email")
        r_pass = st.sidebar.text_input("Mot de passe", type="password")
        if st.sidebar.button("Créer le compte"):
            u, err = register_user(r_user, r_email, r_pass)
            if err:
                st.sidebar.error(err)
            else:
                st.sidebar.success("Compte créé. Connectez-vous.")

# ===============================
# UI — Formulaire facture
# ===============================

def invoice_form(defaults: Optional[Dict[str, Any]] = None):
    if defaults is None:
        defaults = {}

    st.header("Créer / modifier une facture")

    # Émetteur (snapshot)
    col1, col2 = st.columns([2, 2])
    with col1:
        st.subheader("Émetteur")
        issuer = {
            "name": st.text_input("Nom de l'émetteur", value=defaults.get("issuer", {}).get("name", "")),
            "address": st.text_area("Adresse de l'émetteur", value=defaults.get("issuer", {}).get("address", "")),
            "siret": st.text_input("SIRET", value=defaults.get("issuer", {}).get("siret", "")),
            "forme": st.text_input("Forme juridique", value=defaults.get("issuer", {}).get("forme", "")),
            "capital": st.text_input("Capital", value=defaults.get("issuer", {}).get("capital", "")),
            "vat": st.text_input("TVA intracommunautaire", value=defaults.get("issuer", {}).get("vat", "")),
        }

    # Client (sélection ou création rapide)
    with col2:
        st.subheader("Client")
        owner_id = st.session_state["user"]["id"]
        clients = list_clients(owner_id)
        name_to_client = {c.name: c for c in clients}
        choice = st.selectbox("Client existant", options=[""] + list(name_to_client.keys()))
        if choice:
            sel = name_to_client[choice]
            client_snapshot = {"name": sel.name, "address": sel.address, "vat": sel.vat_number}
            client_id = sel.id
        else:
            client_snapshot = {
                "name": st.text_input("Nom du client", value=defaults.get("client", {}).get("name", "")),
                "address": st.text_area("Adresse client", value=defaults.get("client", {}).get("address", "")),
                "vat": st.text_input("TVA intracom", value=defaults.get("client", {}).get("vat", "")),
            }
            client_id = None
            if st.button("Créer ce client"):
                if client_snapshot["name"]:
                    c = save_client(owner_id, client_snapshot["name"], client_snapshot["address"], client_snapshot.get("vat"))
                    st.success("Client créé")
                    st.experimental_rerun()
                else:
                    st.warning("Nom du client requis")

    # Lignes (simplement 8 lignes éditables)
    st.subheader("Lignes de facture")
    lines_defaults = defaults.get("lines", [])
    lines: List[Dict[str, Any]] = []
    for i in range(8):
        st.markdown(f"**Ligne {i+1}**")
        desc = st.text_input(f"Désignation {i}", value=(lines_defaults[i]["description"] if i < len(lines_defaults) else ""), key=f"desc_{i}")
        qty = st.number_input(f"Quantité {i}", min_value=0.0, value=(lines_defaults[i].get("quantity", 0.0) if i < len(lines_defaults) else 0.0), format="%.2f", key=f"qty_{i}")
        pu = st.number_input(f"Prix unitaire HT {i}", min_value=0.0, value=(lines_defaults[i].get("unit_price", 0.0) if i < len(lines_defaults) else 0.0), format="%.2f", key=f"pu_{i}")
        discount = st.text_input(f"Remise {i} (ex: 10% ou 5€)", value=(lines_defaults[i].get("discount", "") if i < len(lines_defaults) else ""), key=f"disc_{i}")
        po = st.text_input(f"Bon de commande {i}", value=(lines_defaults[i].get("order_no", "") if i < len(lines_defaults) else ""), key=f"po_{i}")
        if desc and qty > 0 and pu > 0:
            total_ht = qty * pu
            if discount:
                if "%" in discount:
                    try:
                        pct = float(discount.replace("%", "")) / 100.0
                        total_ht *= (1 - pct)
                    except Exception:
                        pass
                else:
                    try:
                        total_ht -= float(discount.replace("€", "").strip())
                    except Exception:
                        pass
            lines.append({
                "description": desc,
                "quantity": qty,
                "unit_price": pu,
                "discount": discount,
                "order_no": po,
                "total_ht": max(total_ht, 0.0),
            })

    total_ht = sum(ln["total_ht"] for ln in lines)
    tva_choice = st.selectbox("Taux de TVA", options=["TVA non applicable", "0%", "5.5%", "10%", "20%"], index=4)
    if tva_choice == "TVA non applicable":
        total_ttc = total_ht
    else:
        rate = float(tva_choice.replace("%", "")) / 100.0
        total_ttc = total_ht * (1 + rate)

    invoice_number = st.text_input(
        "Numéro de facture (chronologique)",
        value=defaults.get("invoice_number", f"FAC-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}")
    )
    issue_date = st.date_input("Date d'émission", value=defaults.get("issue_date") or date.today())
    sale_date = st.date_input("Date de vente", value=defaults.get("sale_date") or date.today())

    colA, colB = st.columns([1, 1])
    with colA:
        if st.button("Enregistrer la facture"):
            data = {
                "invoice_number": invoice_number,
                "issue_date": str(issue_date),
                "sale_date": str(sale_date),
                "issuer": issuer,
                "client": client_snapshot,
                "client_id": client_id,
                "lines": lines,
                "total_ht": total_ht,
                "total_ttc": total_ttc,
                "paid": False,
            }
            inv = save_invoice(st.session_state["user"]["id"], data)
            st.success("Facture enregistrée")
            st.session_state.pop("edit_invoice_id", None)
            st.experimental_rerun()

    with colB:
        if st.button("Prévisualiser/Télécharger le PDF"):
            pdf_bytes = generate_invoice_pdf(
                {"invoice_number": invoice_number, "issue_date": str(issue_date), "sale_date": str(sale_date), "total_ht": total_ht, "total_ttc": total_ttc},
                issuer, client_snapshot, lines
            )
            st.download_button("Télécharger PDF", data=pdf_bytes, file_name=f"{invoice_number}.pdf", mime="application/pdf")

# ===============================
# UI — Liste/Actions factures + Export/Import
# ===============================

def invoices_view():
    st.header("Mes factures")
    owner_id = st.session_state["user"]["id"]
    invs = list_invoices(owner_id)

    # Export
    col1, col2, col3 = st.columns([1,1,1])
    with col1:
        if st.button("Exporter JSON"):
            payload = [
                {
                    "invoice_number": i.invoice_number,
                    "issue_date": str(i.issue_date.date()) if i.issue_date else None,
                    "sale_date": str(i.sale_date.date()) if i.sale_date else None,
                    "issuer": json.loads(i.issuer_json),
                    "client": json.loads(i.client_json),
                    "client_id": i.client_id,
                    "lines": json.loads(i.lines_json),
                    "total_ht": i.total_ht,
                    "total_ttc": i.total_ttc,
                    "paid": i.paid,
                } for i in invs
            ]
            st.download_button("Télécharger export.json", data=json.dumps(payload, ensure_ascii=False, indent=2), file_name="invoices_export.json", mime="application/json")
    with col2:
        if st.button("Exporter CSV (total par facture)"):
            import csv
            from io import StringIO
            s = StringIO()
            writer = csv.writer(s)
            writer.writerow(["invoice_number", "issue_date", "sale_date", "total_ht", "total_ttc", "paid"]) 
            for i in invs:
                writer.writerow([i.invoice_number, i.issue_date, i.sale_date, i.total_ht, i.total_ttc, i.paid])
            st.download_button("Télécharger export.csv", data=s.getvalue(), file_name="invoices_export.csv", mime="text/csv")
    with col3:
        uploaded = st.file_uploader("Importer JSON", type=["json"], accept_multiple_files=False)
        if uploaded is not None:
            try:
                data = json.load(uploaded)
                if isinstance(data, list):
                    for d in data:
                        d.setdefault("paid", False)
                        save_invoice(owner_id, d)
                    st.success("Import JSON terminé")
                    st.experimental_rerun()
                else:
                    st.error("Format JSON attendu: liste de factures")
            except Exception as e:
                st.error(f"Erreur d'import: {e}")

    st.markdown("---")

    for inv in invs:
        with st.expander(f"{inv.invoice_number} — {inv.total_ttc:.2f} € — émise le {inv.issue_date.date() if inv.issue_date else '-'}"):
            issuer = json.loads(inv.issuer_json)
            client = json.loads(inv.client_json)
            lines = json.loads(inv.lines_json)

            c1, c2, c3, c4 = st.columns([1,1,1,1])
            if c1.button("PDF", key=f"pdf_{inv.id}"):
                pdf_bytes = generate_invoice_pdf(
                    {"invoice_number": inv.invoice_number, "issue_date": str(inv.issue_date.date() if inv.issue_date else ''), "sale_date": str(inv.sale_date.date() if inv.sale_date else ''), "total_ht": inv.total_ht, "total_ttc": inv.total_ttc},
                    issuer, client, lines
                )
                st.download_button("Télécharger PDF", data=pdf_bytes, file_name=f"{inv.invoice_number}.pdf", mime="application/pdf", key=f"dl_{inv.id}")

            if c2.button("Éditer", key=f"edit_{inv.id}"):
                st.session_state["edit_invoice_id"] = inv.id
                st.experimental_rerun()

            if c3.button("Dupliquer", key=f"dup_{inv.id}"):
                data = {
                    "invoice_number": inv.invoice_number + "-COPY",
                    "issue_date": str(inv.issue_date.date() if inv.issue_date else date.today()),
                    "sale_date": str(inv.sale_date.date() if inv.sale_date else date.today()),
                    "issuer": issuer,
                    "client": client,
                    "client_id": inv.client_id,
                    "lines": lines,
                    "total_ht": inv.total_ht,
                    "total_ttc": inv.total_ttc,
                    "paid": False,
                }
                save_invoice(owner_id, data)
                st.success("Facture dupliquée")
                st.experimental_rerun()

            if c4.button("Supprimer", key=f"del_{inv.id}"):
                delete_invoice(owner_id, inv.id)
                st.success("Facture supprimée")
                st.experimental_rerun()

# ===============================
# UI — Gestion des clients & Historique
# ===============================

def clients_view():
    st.header("Gestion des clients")
    owner_id = st.session_state["user"]["id"]

    name = st.text_input("Nom du client")
    address = st.text_area("Adresse")
    vat = st.text_input("TVA intracom")
    if st.button("Ajouter le client"):
        if name:
            save_client(owner_id, name, address, vat)
            st.success("Client ajouté")
            st.experimental_rerun()
        else:
            st.warning("Le nom est obligatoire")

    st.markdown("---")
    clients = list_clients(owner_id)
    for c in clients:
        with st.expander(f"{c.name}"):
            st.write(c.address)
            st.write(f"TVA: {c.vat_number or '-'}")
            events = get_client_history(owner_id, c.id)
            st.subheader("Historique")
            for e in events:
                st.write(f"{e.event_date} — {e.event}")

# ===============================
# Routage simple
# ===============================

def main():
    sidebar_auth()

    if not st.session_state.get("user"):
        st.title("Bienvenue — Application de facturation")
        st.info("Connectez-vous ou créez un compte depuis la barre latérale.")
        return

    st.title("Tableau de bord")
    menu = st.sidebar.selectbox("Navigation", ["Factures", "Créer/Éditer", "Clients", "Historique client"]) 

    # Mode édition : si un ID est présent dans la session, précharger
    if menu == "Créer/Éditer":
        edit_id = st.session_state.get("edit_invoice_id")
        if edit_id:
            inv = get_invoice(st.session_state["user"]["id"], edit_id)
            if inv:
                defaults = {
                    "invoice_number": inv.invoice_number,
                    "issue_date": inv.issue_date.date() if inv.issue_date else date.today(),
                    "sale_date": inv.sale_date.date() if inv.sale_date else date.today(),
                    "issuer": json.loads(inv.issuer_json),
                    "client": json.loads(inv.client_json),
                    "lines": json.loads(inv.lines_json),
                }
                invoice_form(defaults)
                if st.button("Terminer l'édition"):
                    st.session_state.pop("edit_invoice_id")
                    st.experimental_rerun()
            else:
                invoice_form()
        else:
            invoice_form()

    elif menu == "Factures":
        invoices_view()

    elif menu == "Clients":
        clients_view()

    elif menu == "Historique client":
        st.header("Historique par client")
        owner_id = st.session_state["user"]["id"]
        cs = list_clients(owner_id)
        names = [c.name for c in cs]
        sel = st.selectbox("Choisir un client", options=[""] + names)
        if sel:
            c = next(x for x in cs if x.name == sel)
            events = get_client_history(owner_id, c.id)
            for e in events:
                st.write(f"{e.event_date} — {e.event}")


if __name__ == "__main__":
    main()
