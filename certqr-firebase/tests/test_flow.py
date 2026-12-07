"""End-to-end test of the whole flow. Run:  python -m pytest -q tests  (or python tests/test_flow.py)"""
import io
import re
import sys
import tempfile
from email import policy
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pypdf import PdfReader  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

import mailer  # noqa: E402
from app import create_app  # noqa: E402
from db import connect  # noqa: E402


def csrf(client, url):
    html = client.get(url).get_data(as_text=True)
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, f"no csrf token on {url}"
    return m.group(1)


def make_app(tmp):
    return create_app({"DATA_DIR": Path(tmp), "RUN_MAIL_WORKER": False, "ADMIN_PASSWORD": "pw",
                       "BASE_URL": "https://cert.test", "SMTP_HOST": "", "TESTING": True})


def drain(app):
    w = mailer.MailWorker(app)
    conn = connect(Path(app.config["DATA_DIR"]) / "certqr.db")
    n = 0
    while w.make_one_pdf(conn) or w.process_one(conn):
        n += 1
    conn.close()
    return n


def test_full_flow():
    # Windows can't delete PDFs the test client still holds open; ignore that at cleanup
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin = app.test_client()

        # login
        assert admin.get("/admin").status_code == 302
        # the bare address goes straight to the organiser login
        assert admin.get("/", follow_redirects=True).request.path == "/admin/login"
        # the Thriving Talents logo is on the login page and served
        login_page = admin.get("/admin/login").get_data(as_text=True)
        assert "brand/logo.png" in login_page
        assert 'id="pwToggle"' in login_page and 'aria-label="Show password"' in login_page  # show/hide password button
        assert admin.get("/static/brand/logo.png").data[1:4] == b"PNG"
        t = csrf(admin, "/admin/login")
        assert admin.post("/admin/login", data={"csrf_token": t, "password": "nope"}).status_code == 200
        r = admin.post("/admin/login", data={"csrf_token": t, "password": "pw"})
        assert r.status_code == 302

        # create a session with the sample PNG template
        t = csrf(admin, "/admin/sessions/new")
        png = (ROOT / "samples" / "sample-template.png").read_bytes()
        r = admin.post("/admin/sessions/new", data={
            "csrf_token": t, "name": "Digital Skills Workshop 2026", "client_name": "Acme", "event_date": "27 September 2026",
            "slug": "", "status": "open", "email_subject": mailer.DEFAULT_SUBJECT,
            "email_body": mailer.DEFAULT_BODY, "template": (io.BytesIO(png), "cert.png")},
            content_type="multipart/form-data")
        assert r.status_code == 302 and "/design" in r.headers["Location"], r.get_data(as_text=True)[:500]
        ev_id = int(re.search(r"/sessions/(\d+)/", r.headers["Location"]).group(1))

        # place the name
        t = csrf(admin, f"/admin/sessions/{ev_id}/design")
        r = admin.post(f"/admin/sessions/{ev_id}/design", data={
            "csrf_token": t, "name_x": "0.5", "name_y": "0.487", "name_w": "0.62", "name_size": "0.072",
            "name_font": "poppins-bold", "name_color": "#1E2A4A", "name_align": "center", "name_case": "title",
            "then": "qr"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/qr")
        qr_page = admin.get(f"/admin/sessions/{ev_id}/qr").get_data(as_text=True)
        assert "https://cert.test/r/digital-skills-workshop-2026" in qr_page and "<svg" in qr_page
        assert admin.get(f"/admin/sessions/{ev_id}/qr.png").data[:4] == b"\x89PNG"
        # the poster as a PDF and as a PowerPoint slide; no SVG, no print button, no logo above the poster
        assert "Download PDF" in qr_page and "Download slide" in qr_page and "Print poster" not in qr_page
        assert "posterlogo" not in qr_page
        poster = admin.get(f"/admin/sessions/{ev_id}/qr.pdf")
        assert poster.data[:4] == b"%PDF" and "qr-poster-digital-skills-workshop-2026.pdf" in poster.headers["Content-Disposition"]
        page0 = PdfReader(io.BytesIO(poster.data)).pages[0]
        assert "Scan to get your" in page0.extract_text() and "Digital Skills Workshop 2026" in page0.extract_text()
        assert float(page0.mediabox.height) > float(page0.mediabox.width)  # portrait, as set on the QR page
        slide = admin.get(f"/admin/sessions/{ev_id}/qr.pptx")
        assert slide.data[:2] == b"PK" and slide.mimetype.endswith("presentationml.presentation")
        from pptx import Presentation
        deck = Presentation(io.BytesIO(slide.data))
        texts = " ".join(sh.text_frame.text for sh in deck.slides[0].shapes if sh.has_text_frame)
        assert "Digital Skills Workshop 2026" in texts and "E-Certificate" in texts
        assert any(sh.shape_type == 13 for sh in deck.slides[0].shapes)  # the QR picture
        assert admin.get(f"/admin/sessions/{ev_id}/qr.svg").status_code == 404
        sample =admin.get(f"/admin/sessions/{ev_id}/sample.pdf?sample=Test+Person")
        assert sample.data[:4] == b"%PDF"

        # participant registers
        user = app.test_client()
        url = "/r/digital-skills-workshop-2026"
        t = csrf(user, url)
        r = user.post(url, data={"csrf_token": t, "full_name": "", "email": "bad"})
        assert "Enter your full name" in r.get_data(as_text=True)
        r = user.post(url, data={"csrf_token": t, "full_name": "  nur aisyah   BINTI rahman ", "email": "Aisyah@Example.com"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/confirm")
        page = user.get(url + "/confirm").get_data(as_text=True)
        assert "aisyah@example.com" in page
        prev = user.get(url + "/preview.jpg")
        assert prev.status_code == 200 and prev.data[:2] == b"\xff\xd8"  # a JPEG, light enough for mobile data
        t = csrf(user, url + "/confirm")
        r = user.post(url + "/confirm", data={"csrf_token": t})
        assert r.status_code == 302 and "/done/" in r.headers["Location"]
        done_url = r.headers["Location"]
        code, token = done_url.rstrip("/").split("/")[-2:]
        assert "Hi " in user.get(done_url).get_data(as_text=True)

        # PDF contains the formatted name and no certificate ID
        pdf = user.get(f"/c/{code}/{token}")
        assert pdf.status_code == 200 and pdf.data[:4] == b"%PDF"
        text = PdfReader(io.BytesIO(pdf.data)).pages[0].extract_text()
        assert "Nur Aisyah binti Rahman" in " ".join(text.split()), text
        assert code not in text and "Certificate ID" not in text
        assert user.get(f"/c/{code}/wrongtoken").status_code == 404

        # email goes out (outbox mode) with the PDF attached
        assert drain(app) == 1
        emls = list((Path(tmp) / "outbox").glob("*.eml"))
        assert len(emls) == 1
        msg = BytesParser(policy=policy.default).parsebytes(emls[0].read_bytes())
        assert msg["To"] == "aisyah@example.com"
        assert msg["Subject"] == "Your E-Certificate — Digital Skills Workshop 2026"
        atts = [p for p in msg.iter_attachments()]
        assert atts and atts[0].get_content_type() == "application/pdf"
        body_text = msg.get_body(("plain",)).get_content()
        assert f"https://cert.test/c/{code}/{token}" in body_text and "Certificate ID" not in body_text
        assert user.get(done_url.replace("/done/", "/status/")).get_json()["status"] == "sent"

        # the same email can register again, any number of times: each gets its own certificate
        other = app.test_client()
        for who in ("Someone Else", "Third Person"):
            t = csrf(other, url)
            other.post(url, data={"csrf_token": t, "full_name": who, "email": "aisyah@example.com"})
            t = csrf(other, url + "/confirm")
            r = other.post(url + "/confirm", data={"csrf_token": t})
            assert r.status_code == 302 and "/done/" in r.headers["Location"] and token not in r.headers["Location"]
            page = other.get(r.headers["Location"]).get_data(as_text=True)
            assert f"Hi {who.split()[0]}!" in page
        assert drain(app) == 2
        # "send it again" has no limit
        t = csrf(user, done_url)
        for _ in range(4):
            assert "Sending it again" in user.post(done_url.replace("/done/", "/resend/"), data={"csrf_token": t},
                                                 follow_redirects=True).get_data(as_text=True)
            drain(app)

        # the certificate ID verify page is gone
        assert user.get(f"/v/{code}").status_code == 404 and user.get("/v").status_code == 404

        # admin: list, CSV, fix typo
        people = admin.get(f"/admin/sessions/{ev_id}/participants").get_data(as_text=True)
        assert "Nur Aisyah" in people and code not in people and "Certificate ID" not in people
        csv_txt = admin.get(f"/admin/sessions/{ev_id}/participants.csv").get_data(as_text=True)
        assert "aisyah@example.com" in csv_txt and "Certificate ID" not in csv_txt and "Verify" not in csv_txt
        conn = connect(Path(tmp) / "certqr.db")
        pid = conn.execute("SELECT id FROM participants WHERE cert_code=?", (code,)).fetchone()["id"]
        conn.close()
        t = csrf(admin, f"/admin/sessions/{ev_id}/participants")
        admin.post(f"/admin/participants/{pid}/fix", data={"csrf_token": t, "full_name": "Nur Aishah binti Rahman",
                                                           "email": "aisyah@example.com"})
        text = PdfReader(io.BytesIO(user.get(f"/c/{code}/{token}").data)).pages[0].extract_text()
        assert "Nur Aishah binti Rahman" in " ".join(text.split())
        assert drain(app) == 1

        # CSRF is enforced
        assert user.post(url, data={"full_name": "X Y", "email": "x@y.com"}).status_code == 400

        # closing the session
        t = csrf(admin, "/admin")
        admin.post(f"/admin/sessions/{ev_id}/toggle", data={"csrf_token": t})
        assert "Session closed" in app.test_client().get(url).get_data(as_text=True)

        # second session: PDF template + attendance code + duplicate
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(842, 595))
        c.setFont("Helvetica-Bold", 40)
        c.drawCentredString(421, 420, "CERTIFICATE OF ATTENDANCE")
        c.showPage()
        c.save()
        t = csrf(admin, "/admin/sessions/new")
        r = admin.post("/admin/sessions/new", data={
            "csrf_token": t, "name": "Leadership Talk", "client_name": "Acme", "event_date": "3 Oct 2026", "slug": "leadership-talk",
            "access_code": "HALL-A", "status": "open", "email_subject": "", "email_body": "",
            "template": (io.BytesIO(buf.getvalue()), "design.pdf")}, content_type="multipart/form-data")
        assert r.status_code == 302
        u2 = app.test_client()
        t = csrf(u2, "/r/leadership-talk")
        r = u2.post("/r/leadership-talk", data={"csrf_token": t, "full_name": "Tan Wei Ming", "email": "wm@example.com",
                                                "access_code": "wrong"})
        assert "attendance code" in r.get_data(as_text=True)
        u2.post("/r/leadership-talk", data={"csrf_token": t, "full_name": "Tan Wei Ming", "email": "wm@example.com",
                                            "access_code": "hall-a"})
        t = csrf(u2, "/r/leadership-talk/confirm")
        r = u2.post("/r/leadership-talk/confirm", data={"csrf_token": t})
        loc = r.headers["Location"]
        c2, tk2 = loc.rstrip("/").split("/")[-2:]
        text = PdfReader(io.BytesIO(u2.get(f"/c/{c2}/{tk2}").data)).pages[0].extract_text()
        assert "CERTIFICATE OF ATTENDANCE" in text and "Tan Wei Ming" in text

        # duplicate session keeps the design
        t = csrf(admin, "/admin")
        r = admin.post(f"/admin/sessions/{ev_id}/duplicate", data={"csrf_token": t})
        assert r.status_code == 302
        dup_id = int(re.search(r"/sessions/(\d+)/", r.headers["Location"]).group(1))
        assert admin.get(f"/admin/sessions/{dup_id}/template.png").status_code == 200

        # delete session: only from the sessions page, which asks for confirmation first
        assert f"/admin/sessions/{dup_id}/delete" not in admin.get(f"/admin/sessions/{dup_id}/edit").get_data(as_text=True)
        home = admin.get("/admin").get_data(as_text=True)
        assert f"/admin/sessions/{dup_id}/delete" in home and "This can't be undone" in home
        t = csrf(admin, "/admin")
        admin.post(f"/admin/sessions/{dup_id}/delete", data={"csrf_token": t})
        assert admin.get(f"/admin/sessions/{dup_id}/edit").status_code == 404
        print("all checks passed")


def test_email_settings():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin = app.test_client()
        t = csrf(admin, "/admin/login")
        admin.post("/admin/login", data={"csrf_token": t, "password": "pw"})

        # bad sender is rejected and nothing is saved
        t = csrf(admin, "/admin/email")
        r = admin.post("/admin/email", data={"csrf_token": t, "action": "save", "from_email": "nope"})
        assert "Enter the address emails should come from" in r.get_data(as_text=True)

        r = admin.post("/admin/email", data={
            "csrf_token": t, "action": "save", "from_name": "Thriving Talents", "from_email": "certs@tt.example",
            "smtp_host": "smtp.example.com", "smtp_port": "",
            "security": "ssl", "smtp_user": "login", "smtp_password": "s3cret-key"})
        assert r.status_code == 302
        db_file = Path(tmp) / "certqr.db"
        conn = connect(db_file)
        cfg = mailer.mail_settings(conn, app.config)
        assert cfg["MAIL_FROM"] == '"Thriving Talents" <certs@tt.example>' and "MAIL_REPLY_TO" not in cfg
        assert cfg["SMTP_HOST"] == "smtp.example.com" and cfg["SMTP_PORT"] == 465 and cfg["SMTP_SSL"] and not cfg["SMTP_STARTTLS"]
        assert cfg["SMTP_PASSWORD"] == "s3cret-key"
        assert b"s3cret-key" not in db_file.read_bytes()  # stored encrypted
        page = admin.get("/admin/email").get_data(as_text=True)
        assert "s3cret-key" not in page and "certs@tt.example" in page

        # a blank password keeps the saved one; an empty server switches back to outbox mode
        admin.post("/admin/email", data={
            "csrf_token": t, "action": "save", "from_name": "", "from_email": "new@tt.example",
            "smtp_host": "", "security": "starttls", "smtp_user": "login", "smtp_password": ""})
        cfg = mailer.mail_settings(conn, app.config)
        assert cfg["SMTP_PASSWORD"] == "s3cret-key" and cfg["MAIL_FROM"] == "new@tt.example" and not cfg["SMTP_HOST"]

        # the test email goes out with the saved sender
        r = admin.post("/admin/email", data={"csrf_token": t, "action": "test", "to": "me@tt.example"})
        assert "Outbox mode" in r.get_data(as_text=True)
        eml = next((Path(tmp) / "outbox").glob("*.eml")).read_bytes()
        test_msg = BytesParser(policy=policy.default).parsebytes(eml)
        assert test_msg["From"] == "new@tt.example" and test_msg["Reply-To"] is None

        # a changed SECRET_KEY can't read the saved password, and says so
        cfg = mailer.mail_settings(conn, {**app.config, "SECRET_KEY": "different"})
        assert cfg["PASSWORD_UNREADABLE"] and cfg["SMTP_PASSWORD"] == ""
        conn.close()
        print("email settings checks passed")


def test_long_name_shrinks():
    import render
    ev = {"page_w": 842, "page_h": 595, "name_x": .5, "name_y": .5, "name_w": .3, "name_size": .1,
          "name_font": "poppins-bold", "name_color": "#000000", "name_align": "center", "name_case": "as_typed",
          "show_cert_id": 0, "template_file": None, "template_kind": "image", "name": "x"}
    from reportlab.pdfbase import pdfmetrics
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(842, 595))
    render._draw_text_layer(c, ev, "Muhammad Aiman Hakimi bin Abdul Rahman Shah")
    assert pdfmetrics.stringWidth("x", render._font("poppins-bold"), 10) > 0
    assert render.format_name("ANAND a/l MURUGAN", "title") == "Anand a/l Murugan"

    # names that don't fit go onto two lines, split at a space, and each line fits the box
    font, max_w, size = render._font("poppins-bold"), 0.3 * 842, 0.1 * 595
    lines, fs = render.name_lines("Muhammad Aiman Hakimi bin Abdul Rahman Shah", font, size, max_w)
    assert len(lines) == 2 and lines[0] == lines[0].strip() and "bin" in " ".join(lines)
    assert all(pdfmetrics.stringWidth(s, font, fs) <= max_w + 0.01 for s in lines)
    # a single long word is broken between letters
    word = "AHAHSHHSHSHJSJJDJDDHDHDJFJJFJFJFJJFJFJFJKCJJCCJJFJCJJCJKCVJVJJVJJFKSKKSKSKXKXKKX"
    lines, fs = render.name_lines(word, font, size, max_w)
    assert len(lines) == 2 and "".join(lines) == word
    # short names stay on one line at full size
    assert render.name_lines("Ali", font, size, max_w) == (["Ali"], size)


def logged_in_with_session(app, name="Bulk Workshop"):
    """An admin client and the id of a new session using the sample template."""
    admin = app.test_client()
    t = csrf(admin, "/admin/login")
    admin.post("/admin/login", data={"csrf_token": t, "password": "pw"})
    t = csrf(admin, "/admin/sessions/new")
    png = (ROOT / "samples" / "sample-template.png").read_bytes()
    r = admin.post("/admin/sessions/new", data={
        "csrf_token": t, "name": name, "client_name": "Acme", "event_date": "1 Nov 2026", "slug": "", "status": "open",
        "email_subject": "", "email_body": "", "template": (io.BytesIO(png), "cert.png")},
        content_type="multipart/form-data")
    return admin, int(re.search(r"/sessions/(\d+)/", r.headers["Location"]).group(1))


def test_bulk_import_and_downloads():
    import zipfile
    from openpyxl import Workbook
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app)

        wb = Workbook()
        ws = wb.active
        ws.append(["No.", "Full Name", "Email"])
        ws.append([1, "Nur Aisyah binti Rahman", "aisyah@example.com"])
        ws.append([2, "Tan Wei Ming", None])
        ws.append([3, "Anand a/l Murugan", "not-an-email"])
        ws.append([None, None, None])
        ws.append([4, "Siti Nurhaliza", "SITI@example.com"])
        ws.append([5, "Tan Wei Ming", None])  # same name, no email: a duplicate
        ws.append([6, "123", None])
        xlsx = io.BytesIO()
        wb.save(xlsx)

        url = f"/admin/sessions/{ev_id}/import"
        t = csrf(admin, url)
        r = admin.post(url, data={"csrf_token": t, "send_email": "1", "file": (io.BytesIO(xlsx.getvalue()), "names.xlsx")},
                       content_type="multipart/form-data")
        page = r.get_data(as_text=True)
        assert "4 certificates being made" in page, page[:2000]
        assert "Row 4" in page and "Row 7" in page and "Row 8" in page

        conn = connect(Path(tmp) / "certqr.db")
        rows = {r["full_name"]: r for r in conn.execute("SELECT * FROM participants WHERE event_id=?", (ev_id,))}
        conn.close()
        assert set(rows) == {"Nur Aisyah binti Rahman", "Tan Wei Ming", "Anand a/l Murugan", "Siti Nurhaliza"}
        assert all(r["pdf_file"] is None for r in rows.values())
        assert rows["Tan Wei Ming"]["email"] is None and rows["Tan Wei Ming"]["email_status"] == "none"
        assert rows["Anand a/l Murugan"]["email"] is None
        assert rows["Siti Nurhaliza"]["email"] == "siti@example.com"
        assert rows["Siti Nurhaliza"]["email_status"] == "queued"

        # the worker makes all 4 PDFs, then sends only the 2 with an email
        assert drain(app) == 6
        assert len(list((Path(tmp) / "outbox").glob("*.eml"))) == 2

        # uploading the same file again adds nobody
        t = csrf(admin, url)
        r = admin.post(url, data={"csrf_token": t, "file": (io.BytesIO(xlsx.getvalue()), "names.xlsx")},
                       content_type="multipart/form-data")
        assert "0 certificates being made" in r.get_data(as_text=True)

        # CSV with semicolons and no header row
        t = csrf(admin, url)
        csv_bytes = "Lim Mei Ling;mei@example.com\nAhmad Faiz;\n".encode("utf-8")
        r = admin.post(url, data={"csrf_token": t, "file": (io.BytesIO(csv_bytes), "list.csv")},
                       content_type="multipart/form-data")
        assert "2 certificates being made" in r.get_data(as_text=True)
        t = csrf(admin, url)
        r = admin.post(url, data={"csrf_token": t, "file": (io.BytesIO(b"x"), "old.xls")},
                       content_type="multipart/form-data", follow_redirects=True)
        assert ".xlsx" in r.get_data(as_text=True)

        # importing people who are already in the session, with emailing on, emails them again
        t = csrf(admin, url)
        r = admin.post(url, data={"csrf_token": t, "send_email": "1", "file": (io.BytesIO(xlsx.getvalue()), "names.xlsx")},
                       content_type="multipart/form-data")
        page = r.get_data(as_text=True)
        assert "0 certificates being made" in page and "<b>2</b> people were already in this session" in page
        assert drain(app) == 2 + 2  # the 2 CSV names' PDFs, then the 2 people with an email

        # one button emails everyone who has an address but hasn't been emailed (Lim Mei Ling from the CSV)
        people = admin.get(f"/admin/sessions/{ev_id}/participants").get_data(as_text=True)
        assert "Email 1 not yet emailed" in people
        t = csrf(admin, f"/admin/sessions/{ev_id}/participants")
        r = admin.post(f"/admin/sessions/{ev_id}/send-unsent", data={"csrf_token": t}, follow_redirects=True)
        assert "Emailing 1 certificate." in r.get_data(as_text=True)
        assert drain(app) == 1

        # download all as a ZIP; every PDF is ready by now
        z = admin.get(f"/admin/sessions/{ev_id}/certificates.zip")
        assert z.status_code == 200 and z.headers["Content-Type"] == "application/zip"
        zf = zipfile.ZipFile(io.BytesIO(z.data))
        assert len(zf.namelist()) == 6 and "Certificate_Tan_Wei_Ming.pdf" in zf.namelist()
        assert all(zf.read(n)[:4] == b"%PDF" for n in zf.namelist())

        # tick two and download just those; download one on its own
        people = admin.get(f"/admin/sessions/{ev_id}/participants").get_data(as_text=True)
        ids = re.findall(r'name="ids" value="(\d+)"', people)
        assert len(ids) == 6 and "Not emailed" in people
        t = csrf(admin, f"/admin/sessions/{ev_id}/participants")
        z = admin.post(f"/admin/sessions/{ev_id}/certificates.zip", data={"csrf_token": t, "ids": ids[:2]})
        assert len(zipfile.ZipFile(io.BytesIO(z.data)).namelist()) == 2
        # everyone in one PDF, a page each in name order; or just the ticked ones
        combined = admin.get(f"/admin/sessions/{ev_id}/certificates.pdf")
        assert combined.headers["Content-Type"] == "application/pdf" and "attachment" in combined.headers["Content-Disposition"]
        pages = [" ".join(pg.extract_text().split()) for pg in PdfReader(io.BytesIO(combined.data)).pages]
        assert len(pages) == 6 and "Ahmad Faiz" in pages[0] and "Tan Wei Ming" in pages[-1]
        assert all(sum(n in pg for n in ("Ahmad Faiz", "Anand", "Lim Mei Ling", "Nur Aisyah", "Siti", "Tan Wei")) == 1
                   for pg in pages)  # exactly one name on each page
        combined = admin.post(f"/admin/sessions/{ev_id}/certificates.pdf", data={"csrf_token": t, "ids": ids[:2]})
        assert len(PdfReader(io.BytesIO(combined.data)).pages) == 2
        r = admin.post(f"/admin/sessions/{ev_id}/certificates.pdf", data={"csrf_token": t}, follow_redirects=True)
        assert "Tick at least one participant" in r.get_data(as_text=True)
        one = admin.get(f"/admin/participants/{ids[0]}/pdf?dl=1")
        assert one.data[:4] == b"%PDF" and "attachment" in one.headers["Content-Disposition"]

        # someone without an email can be given one, which sends the certificate
        conn = connect(Path(tmp) / "certqr.db")
        tan = conn.execute("SELECT id FROM participants WHERE full_name='Tan Wei Ming'").fetchone()["id"]
        conn.close()
        admin.post(f"/admin/participants/{tan}/fix", data={"csrf_token": t, "full_name": "Tan Wei Ming",
                                                           "email": "wm@example.com"})
        assert drain(app) == 1
        print("bulk import checks passed")


def test_thank_you_page():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app, "Leadership Talk")
        edit = f"/admin/sessions/{ev_id}/edit"
        t = csrf(admin, edit)
        form = {"csrf_token": t, "name": "Leadership Talk", "client_name": "Acme", "event_date": "1 Nov 2026", "slug": "leadership-talk",
                "status": "open", "email_subject": "", "email_body": "",
                "done_heading": "Terima kasih!", "done_title": "Well done, {first_name}",
                "done_message": "See you at {session}.\nBring a friend.", "done_show_view": "1",
                "done_button_label": "Give feedback", "done_button_url": "not a link"}
        assert "full web address" in admin.post(edit, data=form).get_data(as_text=True)
        form["done_button_url"] = "https://forms.gle/abc"
        assert admin.post(edit, data=form).status_code == 302

        preview = admin.get(f"/admin/sessions/{ev_id}/done-preview").get_data(as_text=True)
        assert "Terima kasih!" in preview and "Well done, Nur" in preview

        # live preview from the form's unsaved values, also for a new session
        settings = admin.get(edit).get_data(as_text=True)
        assert 'id="doneTabPreview"' in settings and 'id="doneFrame"' in settings
        assert 'id="doneTabPreview"' in admin.get("/admin/sessions/new").get_data(as_text=True)
        live = admin.post("/admin/done-preview", data={"csrf_token": t, "name": "Draft Talk", "done_heading": "Jumpa lagi",
                          "done_title": "Bye {first_name} from {session}", "done_show_download": "1",
                          "done_button_label": "Survey", "done_button_url": "https://example.com/s"})
        live = live.get_data(as_text=True)
        assert "Jumpa lagi" in live and "Bye Nur from Draft Talk" in live and "Survey" in live
        assert "Preview with a sample name" in live and "Download PDF" in live
        empty = admin.post("/admin/done-preview", data={"csrf_token": t}).get_data(as_text=True)
        assert "Preview with a sample name" in empty  # falls back to the default texts
        assert app.test_client().post("/admin/done-preview", data={}).status_code in (302, 400)

        user = app.test_client()
        t = csrf(user, "/r/leadership-talk")
        user.post("/r/leadership-talk", data={"csrf_token": t, "full_name": "Ali Hassan", "email": "ali@example.com"})
        t = csrf(user, "/r/leadership-talk/confirm")
        done_url = user.post("/r/leadership-talk/confirm", data={"csrf_token": t}).headers["Location"]
        page = user.get(done_url).get_data(as_text=True)
        assert "Terima kasih!" in page and "Well done, Ali" in page and "See you at Leadership Talk." in page
        # the logo is on the participant pages, the admin pages and the QR poster
        for pg in (page, user.get("/r/leadership-talk").get_data(as_text=True),
                   admin.get("/admin").get_data(as_text=True),
                   admin.get(f"/admin/sessions/{ev_id}/qr").get_data(as_text=True),
                   user.get("/r/no-such-session").get_data(as_text=True)):
            assert re.search(r'brand/logo\.png\?v=[0-9a-f]{10}" alt="Thriving Talents"', pg)
        assert 'href="https://forms.gle/abc"' in page and "Give feedback" in page
        assert "Download PDF" not in page and "View certificate" in page

        # empty boxes fall back to the defaults
        form.update(done_heading="", done_title="", done_message="", done_button_label="", done_button_url="",
                    done_show_download="1", csrf_token=csrf(admin, edit))
        admin.post(edit, data=form)
        page = user.get(done_url).get_data(as_text=True)
        assert "Thank You!" in page and "Hi Ali!" in page and "within 10 minutes" in page and "Download PDF" in page
        print("thank-you page checks passed")


OLD_SCHEMA = """
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  event_date TEXT, status TEXT NOT NULL DEFAULT 'open', access_code TEXT, template_file TEXT,
  template_kind TEXT, page_w REAL, page_h REAL, preview_file TEXT, name_x REAL NOT NULL DEFAULT 0.5,
  name_y REAL NOT NULL DEFAULT 0.5, name_w REAL NOT NULL DEFAULT 0.6, name_size REAL NOT NULL DEFAULT 0.07,
  name_font TEXT NOT NULL DEFAULT 'poppins-bold', name_color TEXT NOT NULL DEFAULT '#1E2A4A',
  name_align TEXT NOT NULL DEFAULT 'center', name_case TEXT NOT NULL DEFAULT 'as_typed',
  show_cert_id INTEGER NOT NULL DEFAULT 1, email_subject TEXT, email_body TEXT, created_at TEXT NOT NULL);
CREATE TABLE participants (id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE, full_name TEXT NOT NULL,
  email TEXT NOT NULL, cert_code TEXT NOT NULL UNIQUE, token TEXT NOT NULL, pdf_file TEXT, ip TEXT,
  created_at TEXT NOT NULL, email_status TEXT NOT NULL DEFAULT 'queued',
  email_attempts INTEGER NOT NULL DEFAULT 0, email_error TEXT, email_sent_at TEXT, next_attempt_at TEXT,
  UNIQUE (event_id, email));
CREATE INDEX idx_participants_event ON participants(event_id);
CREATE INDEX idx_participants_mail ON participants(email_status, next_attempt_at);
INSERT INTO events (slug, name, created_at) VALUES ('old', 'Old session', '2026-01-01');
INSERT INTO participants (event_id, full_name, email, cert_code, token, pdf_file, created_at, email_status)
  VALUES (1, 'Old Person', 'old@example.com', 'ABCDEFGH', 'tok', '1-ABCDEFGH.pdf', '2026-01-01', 'sent');
"""


def test_upgrade_old_database():
    """A database made before emails became optional is upgraded on start."""
    import sqlite3
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        conn = sqlite3.connect(Path(tmp) / "certqr.db")
        conn.executescript(OLD_SCHEMA)
        conn.close()
        make_app(tmp)
        conn = connect(Path(tmp) / "certqr.db")
        assert not {r["name"]: r for r in conn.execute("PRAGMA table_info(participants)")}["email"]["notnull"]
        assert tuple(conn.execute("SELECT full_name, email_status FROM participants").fetchone()) == ("Old Person", "sent")
        assert conn.execute("SELECT done_show_download FROM events").fetchone()[0] == 1
        assert conn.execute("SELECT name_layout FROM participants").fetchone()[0] is None  # column added
        indexes = {r["name"] for r in conn.execute("PRAGMA index_list(participants)")}
        assert {"idx_participants_event", "idx_participants_mail"} <= indexes
        conn.execute("INSERT INTO participants (event_id, full_name, cert_code, token, created_at) "
                     "VALUES (1, 'No Email', 'XYZ', 't', '2026-01-02')")
        conn.execute("INSERT INTO participants (event_id, full_name, email, cert_code, token, created_at) "
                     "VALUES (1, 'Same Email', 'old@example.com', 'XYZ2', 't', '2026-01-02')")  # no longer unique
        conn.commit()
        conn.close()
        make_app(tmp)  # starting again changes nothing
        print("upgrade checks passed")


def test_old_default_wording_replaced():
    """Sessions saved with the old default wording switch to the new defaults once; custom wording stays."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        conn = connect(Path(tmp) / "certqr.db")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        old_body = ("Hi {name},\n\nThank you for joining {session}. Your certificate of participation is attached "
                    "to this email.\n\nYou can also download it any time here:\n{download_link}\n")
        add = ("INSERT INTO events (slug, name, email_subject, email_body, done_heading, done_title, done_message, "
               "created_at) VALUES (?,?,?,?,?,?,?, '2026-01-01')")
        conn.execute(add, ("old", "Old", "Your certificate — {session}", old_body + "\n", "You're all set",
                           "Certificate ready, {first_name}!", ""))
        conn.execute(add, ("custom", "Custom", "Hello {session}", "My own text", "Terima kasih!", "Hi {name}",
                           "Custom message"))
        conn.execute("PRAGMA user_version = 0")  # as on a database made before this change
        conn.commit()
        conn.close()
        make_app(tmp)
        conn = connect(Path(tmp) / "certqr.db")
        rows = {r["slug"]: r for r in conn.execute("SELECT * FROM events")}
        assert [rows["old"][k] for k in ("email_subject", "email_body", "done_heading", "done_title")] == [None] * 4
        assert (rows["custom"]["email_subject"], rows["custom"]["done_heading"]) == ("Hello {session}", "Terima kasih!")
        # a session an admin later sets back to the old wording keeps it: the update runs only once
        conn.execute("UPDATE events SET done_heading=\"You're all set\" WHERE slug='old'")
        conn.commit()
        conn.close()
        app = make_app(tmp)
        conn = connect(Path(tmp) / "certqr.db")
        assert conn.execute("SELECT done_heading FROM events WHERE slug='old'").fetchone()[0] == "You're all set"
        ev = conn.execute("SELECT * FROM events WHERE slug='custom'").fetchone()
        conn.close()
        # the old session now shows the new defaults in the email and the thank-you page
        with app.app_context():
            from app import done_texts
            old = connect(Path(tmp) / "certqr.db").execute("SELECT * FROM events WHERE slug='old'").fetchone()
            texts = done_texts(old, "Ali Bin Abu")
            assert texts["title"] == "Hi Ali!" and "within 10 minutes" in texts["message"]
            assert done_texts(ev, "Ali")["message"] == "Custom message"
        assert mailer.DEFAULT_SUBJECT.startswith("Your E-Certificate")


def pdf_fonts(data):
    """Names of the fonts embedded in a PDF's first page."""
    page = PdfReader(io.BytesIO(data)).pages[0]
    return {str(f.get_object()["/BaseFont"]) for f in page["/Resources"]["/Font"].values()}


def test_fonts():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app, "Font Session")
        design = f"/admin/sessions/{ev_id}/design"
        page = admin.get(design).get_data(as_text=True)
        assert '<optgroup label="Script / curvy">' in page and "Great Vibes" in page

        def place(font):
            t = csrf(admin, design)
            return admin.post(design, data={"csrf_token": t, "name_x": "0.5", "name_y": "0.5", "name_w": "0.6",
                                             "name_size": "0.07", "name_font": font, "name_color": "#000000",
                                             "name_align": "center", "name_case": "as_typed"})

        # a built-in script font ends up in the certificate
        place("great-vibes")
        page = admin.get(design).get_data(as_text=True)
        assert re.search(r'data-key="great-vibes" data-label="Great Vibes"\s+aria-selected="true"', page)
        assert len(re.findall(r'aria-selected="true"', page)) == 1  # only the chosen font is marked
        assert any("GreatVibes" in f for f in pdf_fonts(admin.get(f"/admin/sessions/{ev_id}/sample.pdf").data))

        # upload a font, use it, then delete it
        t = csrf(admin, "/admin/fonts")
        ttf = (ROOT / "static" / "fonts" / "Allura-Regular.ttf").read_bytes()
        r = admin.post("/admin/fonts", data={"csrf_token": t, "name": "My Brand Script",
                                             "font": (io.BytesIO(ttf), "brand.ttf")},
                       content_type="multipart/form-data", follow_redirects=True)
        assert "Added the font" in r.get_data(as_text=True)
        conn = connect(Path(tmp) / "certqr.db")
        key = conn.execute("SELECT key FROM fonts WHERE name='My Brand Script'").fetchone()["key"]
        conn.close()
        assert admin.get(f"/admin/fonts/{key}.ttf").data == ttf
        assert app.test_client().get(f"/admin/fonts/{key}.ttf").status_code == 302  # admins only
        page = admin.get(design).get_data(as_text=True)
        assert '<optgroup label="Uploaded">' in page and "My Brand Script" in page
        place(key)
        conn = connect(Path(tmp) / "certqr.db")
        assert conn.execute("SELECT name_font FROM events WHERE id=?", (ev_id,)).fetchone()[0] == key
        conn.close()
        assert any("Allura" in f for f in pdf_fonts(admin.get(f"/admin/sessions/{ev_id}/sample.pdf").data))

        # files that aren't usable fonts are refused with a clear message
        for data, name, msg in ((b"OTTO" + b"\0" * 64, "x.otf", "PostScript outlines"),
                                (b"wOF2" + b"\0" * 64, "x.woff2", "web font"),
                                (b"not a font", "x.ttf", "look like a font file")):
            t = csrf(admin, "/admin/fonts")
            r = admin.post("/admin/fonts", data={"csrf_token": t, "font": (io.BytesIO(data), name)},
                           content_type="multipart/form-data", follow_redirects=True)
            assert msg in r.get_data(as_text=True), name

        # deleting it moves the session back to the default font
        t = csrf(admin, "/admin/fonts")
        r = admin.post(f"/admin/fonts/{key}/delete", data={"csrf_token": t}, follow_redirects=True)
        assert "1 session(s) now use Poppins Bold" in r.get_data(as_text=True)
        conn = connect(Path(tmp) / "certqr.db")
        assert conn.execute("SELECT name_font FROM events WHERE id=?", (ev_id,)).fetchone()[0] == "poppins-bold"
        conn.close()
        assert not (Path(tmp) / "fonts" / f"{key}.ttf").exists()
        print("font checks passed")


def test_resend_uses_current_design():
    import time
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app, "Resend Session")
        slug = "resend-session"
        user = app.test_client()
        t = csrf(user, f"/r/{slug}")
        user.post(f"/r/{slug}", data={"csrf_token": t, "full_name": "Ali Hassan", "email": "ali@example.com"})
        t = csrf(user, f"/r/{slug}/confirm")
        code, token = user.post(f"/r/{slug}/confirm", data={"csrf_token": t}).headers["Location"].rstrip("/").split("/")[-2:]
        assert drain(app) == 1
        first = sorted((Path(tmp) / "outbox").glob("*.eml"))[-1]
        att = BytesParser(policy=policy.default).parsebytes(first.read_bytes())
        assert any("Poppins" in f for f in pdf_fonts(next(att.iter_attachments()).get_content()))

        # change the font after the certificate was sent, then resend it
        time.sleep(1.1)  # design changes are recorded to the second
        t = csrf(admin, f"/admin/sessions/{ev_id}/design")
        admin.post(f"/admin/sessions/{ev_id}/design", data={
            "csrf_token": t, "name_x": "0.5", "name_y": "0.5", "name_w": "0.6", "name_size": "0.07",
            "name_font": "great-vibes", "name_color": "#000000", "name_align": "center", "name_case": "as_typed"})
        conn = connect(Path(tmp) / "certqr.db")
        pid = conn.execute("SELECT id FROM participants WHERE cert_code=?", (code,)).fetchone()["id"]
        conn.close()
        t = csrf(admin, f"/admin/sessions/{ev_id}/participants")
        admin.post(f"/admin/participants/{pid}/resend", data={"csrf_token": t})
        assert drain(app) == 2  # saving the design queued the certificate to be re-made, then it's emailed
        emls = sorted((Path(tmp) / "outbox").glob("*.eml"), key=lambda f: f.stat().st_mtime)
        att = BytesParser(policy=policy.default).parsebytes(emls[-1].read_bytes())
        fonts = pdf_fonts(next(att.iter_attachments()).get_content())
        assert any("GreatVibes" in f for f in fonts) and not any("Poppins" in f for f in fonts), fonts
        # the download link now gives the same, updated certificate
        assert any("GreatVibes" in f for f in pdf_fonts(user.get(f"/c/{code}/{token}").data))
        # sending again without another design change doesn't re-make it
        made = (Path(tmp) / "certs").glob(f"*{code}.pdf").__next__().stat().st_mtime
        admin.post(f"/admin/participants/{pid}/resend", data={"csrf_token": t})
        assert drain(app) == 1
        assert (Path(tmp) / "certs").glob(f"*{code}.pdf").__next__().stat().st_mtime == made
        print("resend design checks passed")


def test_combined_pdf_with_pdf_design():
    """With a PDF design every page must get its own name (pypdf would otherwise share one page)."""
    import render
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(842, 595))
        c.setFont("Helvetica-Bold", 40)
        c.drawCentredString(421, 420, "CERTIFICATE OF ATTENDANCE")
        c.showPage()
        c.save()
        (Path(tmp) / "d.pdf").write_bytes(buf.getvalue())
        ev = {"name": "Talk", "template_file": "d.pdf", "template_kind": "pdf", "page_w": 842, "page_h": 595,
              "name_x": .5, "name_y": .5, "name_w": .6, "name_size": .07, "name_font": "poppins-bold",
              "name_color": "#000000", "name_align": "center", "name_case": "as_typed"}
        out = io.BytesIO()
        names = ["Alpha One", "Bravo Two", "Charlie Three"]
        render.render_many(ev, names, tmp, out)
        pages = [" ".join(p.extract_text().split()) for p in PdfReader(io.BytesIO(out.getvalue())).pages]
        assert len(pages) == 3
        for name, page in zip(names, pages):
            assert "CERTIFICATE OF ATTENDANCE" in page and name in page
            assert sum(n in page for n in names) == 1, page


def test_client_search_qr_and_email_extras():
    import render
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app, "Leadership Bootcamp")
        db_file = Path(tmp) / "certqr.db"

        # static files carry a version and can be kept by browsers; the session cards use small thumbnails
        home = admin.get("/admin").get_data(as_text=True)
        css_url = re.search(r'href="(/static/app\.css\?v=[0-9a-f]{10})"', home).group(1)
        r = admin.get(css_url)
        assert r.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert "fonts/web/Poppins-Bold.woff2" in r.get_data(as_text=True)
        assert admin.get("/static/fonts/web/Poppins-Bold.woff2").data[:4] == b"wOF2"
        thumb_url = re.search(r'src="(/admin/sessions/\d+/thumb\.jpg\?v=[^"]+)"', home).group(1).replace("&amp;", "&")
        r = admin.get(thumb_url)
        assert r.data[:2] == b"\xff\xd8" and "private" in r.headers["Cache-Control"]  # a JPEG
        from PIL import Image as PILImage
        assert max(PILImage.open(io.BytesIO(r.data)).size) <= 560
        assert admin.get(thumb_url).data == r.data  # made once, then reused

        # new sessions use Poppins Bold
        conn = connect(db_file)
        assert conn.execute("SELECT name_font FROM events WHERE id=?", (ev_id,)).fetchone()[0] == "poppins-bold"
        conn.close()

        # a client name is saved, shown on the session card and searchable
        t = csrf(admin, f"/admin/sessions/{ev_id}/edit")
        page = admin.get(f"/admin/sessions/{ev_id}/edit").get_data(as_text=True)
        assert "Start from a sample" not in page and "Session link" in page and "Registration" not in page
        # the default thank-you text is filled in as editable text, not a grey hint
        assert 'value="Thank You!"' in page and 'value="Hi {first_name}!"' in page and "within 10 minutes" in page
        # one card per section, a menu to jump between them, the save button on top
        for sec in ("sec-details", "sec-signup", "sec-design", "sec-email", "sec-done"):
            assert f'id="{sec}"' in page and f'href="#{sec}"' in page
        assert page.index("Save changes") < page.index('id="sec-details"')
        assert 'data-insert="{name}"' in page and 'id="tabPreview"' in page
        assert f"/admin/sessions/{ev_id}/thumb.jpg" in page  # the current design is shown
        png = (ROOT / "samples" / "sample-template.png").read_bytes()
        r = admin.post(f"/admin/sessions/{ev_id}/edit", data={
            "csrf_token": t, "name": "Leadership Bootcamp", "client_name": "  ", "event_date": "",
            "slug": "leadership-bootcamp", "status": "open"})
        assert r.status_code == 200 and "Enter the client name." in r.get_data(as_text=True)  # client name is required
        r = admin.post(f"/admin/sessions/{ev_id}/edit", data={
            "csrf_token": t, "name": "Leadership Bootcamp", "client_name": "Petronas", "event_date": "",
            "slug": "leadership-bootcamp", "status": "open", "email_subject": "Hi {name} from {client}",
            "email_body": "Hello {name},\n\nSee [our site](https://thrivingtalents.com) or https://x.example/a.\n"
                          "{picture:000000000000}\n{download_link}", "done_show_download": "1"})
        assert r.status_code == 302, r.get_data(as_text=True)[:400]
        assert "Petronas" in admin.get("/admin").get_data(as_text=True)
        t = csrf(admin, f"/admin/sessions/{ev_id}/import")
        admin.post(f"/admin/sessions/{ev_id}/import", data={
            "csrf_token": t, "send_email": "1",
            "file": (io.BytesIO(b"Name,Email\nSiti Zulaikha,siti@example.com\n"), "n.csv")},
            content_type="multipart/form-data")
        # the search finds sessions by session or client name, not by participant
        found = admin.get("/admin?q=zulaikha").get_data(as_text=True)
        assert "Siti Zulaikha" not in found and "Leadership Bootcamp" not in found and "0 sessions" in found
        assert "Leadership Bootcamp" not in admin.get("/admin?q=siti%40example.com").get_data(as_text=True)
        assert "Leadership Bootcamp" in admin.get("/admin?q=petro").get_data(as_text=True)  # by client name
        assert "Leadership Bootcamp" in admin.get("/admin?q=bootcamp").get_data(as_text=True)  # by session name
        assert "Leadership Bootcamp" not in admin.get("/admin?q=%25").get_data(as_text=True)  # % is searched literally

        # the QR link can be changed on the QR page, and the poster can be landscape
        t = csrf(admin, f"/admin/sessions/{ev_id}/qr")
        r = admin.post(f"/admin/sessions/{ev_id}/qr", data={"csrf_token": t, "action": "slug", "slug": "Lead 2026"})
        assert r.status_code == 302
        assert "https://cert.test/r/lead-2026" in admin.get(f"/admin/sessions/{ev_id}/qr").get_data(as_text=True)
        assert app.test_client().get("/r/lead-2026").status_code == 200
        r = admin.post(f"/admin/sessions/{ev_id}/qr", data={"csrf_token": t, "action": "slug", "slug": "x"})
        assert "3-60 lowercase letters" in r.get_data(as_text=True)
        admin.post(f"/admin/sessions/{ev_id}/qr", data={"csrf_token": t, "action": "layout", "qr_layout": "landscape"})
        page = admin.get(f"/admin/sessions/{ev_id}/qr").get_data(as_text=True)
        assert 'class="poster land"' in page and "size:A4 landscape" in page

        # pictures for emails: uploaded, served to the admin, and sent inside the email
        from PIL import Image
        pic = io.BytesIO()
        Image.new("RGB", (2400, 600), "#6D5BFF").save(pic, "PNG")
        r = admin.post("/admin/email-pictures", data={"csrf_token": t, "picture": (io.BytesIO(pic.getvalue()), "b.png")},
                       content_type="multipart/form-data")
        key = r.get_json()["key"]
        assert Image.open(io.BytesIO(admin.get(f"/admin/email-pictures/{key}").data)).width == 1200  # made smaller
        bad = admin.post("/admin/email-pictures", data={"csrf_token": t, "picture": (io.BytesIO(b"nope"), "x.png")},
                         content_type="multipart/form-data")
        assert bad.status_code == 400
        conn = connect(db_file)
        conn.execute("UPDATE events SET email_body=? WHERE id=?",
                     (f"Hello {{name}},\n[Feedback form](https://forms.gle/abc)\n"
                      f"{{picture:{key}:50:center:https://forms.gle/pic}}\nBye", ev_id))
        conn.commit()
        conn.close()
        assert drain(app) == 2  # the certificate is made, then emailed
        msg = BytesParser(policy=policy.default).parsebytes(next((Path(tmp) / "outbox").glob("*.eml")).read_bytes())
        assert msg["Subject"] == "Hi Siti Zulaikha from Petronas"
        assert msg["Reply-To"] is None and msg["Auto-Submitted"] == "auto-generated"
        html_part = msg.get_body(("html",))
        text_part = msg.get_body(("plain",))
        assert '<a href="https://forms.gle/abc"' in html_part.get_content()  # older [text](link) messages still work
        # the picture is shown from the web (not carried in the email, so there's nothing to download) and
        # opens its link when clicked
        pic_url = f"https://cert.test/email-pictures/{key}.jpg"
        assert re.search(r'<a href="https://forms.gle/pic"[^>]*><img src="' + re.escape(pic_url),
                         html_part.get_content()) and "cid:" not in html_part.get_content()
        assert "Feedback form (https://forms.gle/abc)" in text_part.get_content()
        assert "https://forms.gle/pic" in text_part.get_content()  # a linked picture leaves its link in plain text
        assert "picture:" not in text_part.get_content() and "Please don't reply" in text_part.get_content()
        assert not [p for p in msg.walk() if p.get_content_maintype() == "image"]
        assert [a.get_filename() for a in msg.iter_attachments()] == ["Certificate_Siti_Zulaikha.pdf"]
        # the picture's address works for anyone (participants aren't signed in); wrong names don't
        anon = app.test_client()
        r = anon.get(f"/email-pictures/{key}.jpg")
        assert r.status_code == 200 and r.mimetype == "image/jpeg" and "attachment" not in r.headers.get(
            "Content-Disposition", "")
        assert anon.get(f"/email-pictures/{key}.png").status_code == 404
        assert anon.get("/email-pictures/000000000000.jpg").status_code == 404

        # the email preview uses the form's unsaved text
        t = csrf(admin, f"/admin/sessions/{ev_id}/edit")
        prev = admin.post("/admin/email-preview", data={
            "csrf_token": t, "name": "Preview Day", "client_name": "Acme", "email_subject": "For {client}",
            "email_body": f"Dear {{name}}\n<b>bold?</b> [Site](https://a.example)\n{{picture:{key}}}"}).get_data(as_text=True)
        assert "For Acme" in prev and "Dear Nur Aisyah" in prev and "&lt;b&gt;bold?" in prev
        assert '<a href="https://a.example"' in prev and f"/admin/email-pictures/{key}" in prev
        # a picture can be given a size (share of the email's width) and a position
        prev = admin.post("/admin/email-preview", data={
            "csrf_token": t, "name": "Preview Day", "email_body": f"Hi\n{{picture:{key}:40:center}}\nBye"}).get_data(as_text=True)
        assert "text-align:center" in prev and 'width="256"' in prev and "width:40%" in prev
        sized = mailer.body_html(f"{{picture:{key}:500:right}}", lambda k: "x.png")
        assert "text-align:right" in sized and "width:100%" in sized  # sizes are kept between 10% and 100%
        assert mailer.body_text(f"A\n{{picture:{key}:40:center}}\nB") == "A\n\nB\n"
        # a picture with a link: the link is the picture's size, and a picture without a size can have one too
        linked = mailer.body_html(f"{{picture:{key}:40:right:https://a.example/f?x=1&y=2}}\nB", lambda k: "x.png")
        assert ('<a href="https://a.example/f?x=1&amp;y=2" target="_blank" style="display:inline-block;width:40%'
                in linked and "text-align:right" in linked and linked.endswith("</a></div>B"))
        unsized = mailer.body_html(f"{{picture:{key}:https://a.example}}", lambda k: "x.png")
        assert unsized.startswith('<a href="https://a.example" target="_blank"><img src="x.png"')
        prev = admin.post("/admin/email-preview", data={
            "csrf_token": t, "name": "Preview Day",
            "email_body": f"{{picture:{key}:60:left:https://forms.gle/x}}"}).get_data(as_text=True)
        assert f'<a href="https://forms.gle/x" target="_blank"' in prev and f"/admin/email-pictures/{key}" in prev

        # links in a message: trailing full stops stay outside, other HTML is escaped
        html_out = mailer.body_html("Go to https://a.example/x. <script>", lambda k: None)
        assert '<a href="https://a.example/x" ' in html_out and "</a>. &lt;script&gt;" in html_out

    # a name on two lines stays centred on the box's middle instead of moving up
    ev = {"page_w": 842, "page_h": 595, "name_x": .5, "name_y": .5, "name_w": .3, "name_size": .1,
          "name_font": "poppins-bold", "name_color": "#000000", "name_align": "center", "name_case": "as_typed"}

    def baselines(name):
        ys = []

        class Rec:
            def __getattr__(self, attr):
                return lambda *a: ys.append(a[1]) if attr == "drawCentredString" else None
        render._draw_text_layer(Rec(), ev, name)
        return ys
    one = baselines("Ali")
    two = baselines("Muhammad Aiman Hakimi bin Abdul Rahman Shah")
    assert len(one) == 1 and len(two) == 2
    font = render._font("poppins-bold")
    _, fs = render.name_lines("Muhammad Aiman Hakimi bin Abdul Rahman Shah", font, 59.5, 0.3 * 842)
    asc, desc = render.pdfmetrics.getAscentDescent(font, fs)
    middle = (two[0] + two[1]) / 2 + (asc + desc) / 2
    assert abs(middle - 595 / 2) < 0.01


class FakeSMTP:
    """A tiny mail server on localhost that counts connections and messages, and can drop connections."""

    def __init__(self):
        import socketserver
        import threading
        self.connections, self.messages, self.drop_open = 0, [], False
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                fake.connections += 1
                conn_no = fake.connections
                say = lambda line: self.wfile.write(line.encode() + b"\r\n")  # noqa: E731
                say("220 fake ready")
                for raw in self.rfile:
                    cmd = raw.decode().strip().upper()
                    if cmd == "NOOP" and fake.drop_open == conn_no:
                        return  # the server hung up on an open connection
                    if cmd.startswith("EHLO"):
                        say("250 fake")
                    elif cmd == "DATA":
                        say("354 go ahead")
                        body = b"".join(iter(self.rfile.readline, b".\r\n"))
                        fake.messages.append(body)
                        say("250 queued")
                    elif cmd == "QUIT":
                        say("221 bye")
                        return
                    else:  # MAIL, RCPT, NOOP, RSET
                        say("250 ok")

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def test_mail_queue_reuses_connection():
    """The queue sends a run of emails over one mail-server connection instead of logging in for each."""
    from email.message import EmailMessage
    fake = FakeSMTP()
    cfg = {"SMTP_HOST": "127.0.0.1", "SMTP_PORT": fake.port, "SMTP_USER": "", "SMTP_PASSWORD": "",
           "SMTP_SSL": False, "SMTP_STARTTLS": False, "MAIL_FROM": "a@cert.test"}

    def msg(i):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "a@cert.test", f"p{i}@cert.test", f"Certificate {i}"
        m.set_content("hi")
        return m

    smtp = mailer.MailConnection()
    try:
        for i in range(5):
            smtp.send(cfg, msg(i), None)
        assert len(fake.messages) == 5 and fake.connections == 1
        # changed mail settings (here the password) start a new connection
        smtp.send({**cfg, "SMTP_PASSWORD": "new"}, msg(5), None)
        assert len(fake.messages) == 6 and fake.connections == 2
        # a connection the server dropped is noticed and replaced, and the email still goes out
        fake.drop_open = fake.connections
        smtp.send({**cfg, "SMTP_PASSWORD": "new"}, msg(6), None)
        assert len(fake.messages) == 7 and fake.connections == 3
        # the connection is renewed after MAX_EMAILS
        smtp.sent = smtp.MAX_EMAILS
        smtp.send({**cfg, "SMTP_PASSWORD": "new"}, msg(7), None)
        assert len(fake.messages) == 8 and fake.connections == 4
        # and closed after a quiet spell
        smtp.last_used -= smtp.IDLE_SECONDS + 1
        smtp.close_if_idle()
        assert smtp.server is None
    finally:
        smtp.close()
        fake.stop()


def test_person_layout():
    """One participant can have their own name layout; everyone else keeps the session design."""
    import time
    import app as app_module
    app_module.limiter.hits.clear()  # the login limiter is shared by every test in this process
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        app = make_app(tmp)
        admin, ev_id = logged_in_with_session(app, "Layout Session")
        url = f"/admin/sessions/{ev_id}/import"
        t = csrf(admin, url)
        csv = "Name,Email\nAlpha Person,alpha@example.com\nBravo Person,\n"
        admin.post(url, data={"csrf_token": t, "send_email": "1", "file": (io.BytesIO(csv.encode()), "n.csv")},
                   content_type="multipart/form-data")
        drain(app)
        conn = connect(Path(tmp) / "certqr.db")
        ids = {r["full_name"]: r["id"] for r in conn.execute("SELECT id, full_name FROM participants")}
        conn.close()
        a, b = ids["Alpha Person"], ids["Bravo Person"]
        sent_before = len(list((Path(tmp) / "outbox").glob("*.eml")))

        # the editor for one person: their name, a save for them only, no session-wide buttons
        page = admin.get(f"/admin/participants/{a}/design").get_data(as_text=True)
        assert "Certificate for Alpha Person" in page and 'value="Alpha Person" readonly' in page
        assert "Save for this person only" in page and "Save and get QR code" not in page
        assert "Use session design" not in page  # nothing to go back from yet
        assert "Email it to alpha@example.com again" in page
        assert "Use session design" not in admin.get(f"/admin/participants/{b}/design").get_data(as_text=True)
        assert "Email it to" not in admin.get(f"/admin/participants/{b}/design").get_data(as_text=True)

        lay = {"name_x": "0.3", "name_y": "0.6", "name_w": "0.4", "name_size": "0.05", "name_font": "great-vibes",
               "name_color": "#031966", "name_align": "left", "name_case": "upper"}
        t = csrf(admin, f"/admin/participants/{a}/design")
        r = admin.post(f"/admin/participants/{a}/design", data={"csrf_token": t, **lay})
        assert r.status_code == 302 and r.headers["Location"].endswith(f"/admin/participants/{a}/design")
        assert drain(app) == 0  # saved straight away; not emailed unless ticked
        page = admin.get(f"/admin/participants/{a}/design").get_data(as_text=True)
        assert 'value="0.3"' in page and 'value="0.4"' in page and "Use session design" in page
        assert 'value="great-vibes" data-css="CQ Great Vibes" selected' in page

        def fonts(pid):
            return pdf_fonts(admin.get(f"/admin/participants/{pid}/pdf").data)
        assert any("GreatVibes" in f for f in fonts(a)) and any("Poppins" in f for f in fonts(b))
        text = PdfReader(io.BytesIO(admin.get(f"/admin/participants/{a}/pdf").data)).pages[0].extract_text()
        assert "ALPHA PERSON" in text  # their own letter case

        # marked on the participants list, and counted on the session's design page
        people = admin.get(f"/admin/sessions/{ev_id}/participants").get_data(as_text=True)
        assert people.count(">Custom layout</a>") == 1
        assert f'href="/admin/participants/{b}/design"' in people
        assert "1 participant has their own name layout" in admin.get(f"/admin/sessions/{ev_id}/design").get_data(as_text=True)

        # one PDF for everyone: each page in its own person's layout
        pages = PdfReader(io.BytesIO(admin.get(f"/admin/sessions/{ev_id}/certificates.pdf").data)).pages
        assert len(pages) == 2  # ordered by name: Alpha, Bravo
        assert "ALPHA PERSON" in pages[0].extract_text()  # Alpha's own letter case
        assert "Bravo Person" in pages[1].extract_text() and "BRAVO" not in pages[1].extract_text()

        # a later session design change moves Bravo but not Alpha
        time.sleep(1.1)
        t = csrf(admin, f"/admin/sessions/{ev_id}/design")
        admin.post(f"/admin/sessions/{ev_id}/design", data={"csrf_token": t, **lay, "name_font": "montserrat-bold",
                                                            "name_case": "as_typed"})
        drain(app)
        assert any("GreatVibes" in f for f in fonts(a)) and any("Montserrat" in f for f in fonts(b))
        # fixing the spelling keeps their layout
        t = csrf(admin, f"/admin/sessions/{ev_id}/participants")
        admin.post(f"/admin/participants/{a}/fix", data={"csrf_token": t, "full_name": "Alpha Persona", "email": "alpha@example.com"})
        drain(app)
        assert any("GreatVibes" in f for f in fonts(a))
        assert "ALPHA PERSONA" in PdfReader(io.BytesIO(admin.get(f"/admin/participants/{a}/pdf").data)).pages[0].extract_text()

        # saving with the box ticked emails the new certificate
        t = csrf(admin, f"/admin/participants/{a}/design")
        admin.post(f"/admin/participants/{a}/design", data={"csrf_token": t, **lay, "name_size": "0.06", "resend": "1"})
        drain(app)
        emls = sorted((Path(tmp) / "outbox").glob("*.eml"), key=lambda f: f.stat().st_mtime)
        assert len(emls) > sent_before
        att = BytesParser(policy=policy.default).parsebytes(emls[-1].read_bytes())
        assert any("GreatVibes" in f for f in pdf_fonts(next(att.iter_attachments()).get_content()))

        # back to the session design
        t = csrf(admin, f"/admin/participants/{a}/design")
        r = admin.post(f"/admin/participants/{a}/design", data={"csrf_token": t, **lay, "action": "reset"})
        assert r.headers["Location"].endswith(f"/admin/sessions/{ev_id}/participants")
        assert any("Montserrat" in f for f in fonts(a)) and not any("GreatVibes" in f for f in fonts(a))
        conn = connect(Path(tmp) / "certqr.db")
        assert conn.execute("SELECT name_layout FROM participants WHERE id=?", (a,)).fetchone()[0] is None
        conn.close()
        assert ">Custom layout</a>" not in admin.get(f"/admin/sessions/{ev_id}/participants").get_data(as_text=True)
        print("person layout checks passed")


if __name__ == "__main__":
    test_mail_queue_reuses_connection()
    test_client_search_qr_and_email_extras()
    test_full_flow()
    test_email_settings()
    test_long_name_shrinks()
    test_bulk_import_and_downloads()
    test_thank_you_page()
    test_upgrade_old_database()
    test_fonts()
    test_resend_uses_current_design()
    test_combined_pdf_with_pdf_design()
    test_person_layout()
