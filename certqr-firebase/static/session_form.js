(function () {
  const $ = (id) => document.getElementById(id);
  const body = $("body"), form = $("sessionForm");
  const csrf = form.querySelector('input[name="csrf_token"]').value;

  // put text into a box where the cursor is (or at the end), keeping the cursor after it
  function insertInto(el, text) {
    const start = el.selectionStart ?? el.value.length, end = el.selectionEnd ?? start;
    el.value = el.value.slice(0, start) + text + el.value.slice(end);
    el.focus();
    el.selectionStart = el.selectionEnd = start + text.length;
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // ---- "Insert" buttons: the email's go into the message, the thank-you page's into the box last used
  let doneBox = $("dt");
  ["dh", "dt", "dm"].forEach(id => $(id).addEventListener("focus", () => { doneBox = $(id); }));
  document.querySelectorAll("[data-insert]").forEach(b => {
    b.addEventListener("mousedown", (e) => e.preventDefault());  // keep the cursor where it is
    b.addEventListener("click", () => insertInto(b.dataset.target === "body" ? body : doneBox, b.dataset.insert));
  });

  // ---- links
  const panel = $("linkPanel"), lnText = $("lnText"), lnUrl = $("lnUrl"), lnErr = $("lnErr");
  let saved = [0, 0];
  $("addLink").addEventListener("click", () => {
    saved = [body.selectionStart, body.selectionEnd];
    lnText.value = body.value.slice(saved[0], saved[1]).trim();  // selected words become the link text
    lnUrl.value = ""; lnErr.hidden = true; panel.hidden = false;
    (lnText.value ? lnUrl : lnText).focus();
  });
  $("lnCancel").addEventListener("click", () => { panel.hidden = true; body.focus(); });
  function insertLink() {
    let url = lnUrl.value.trim();
    if (url && !/^https?:\/\//i.test(url) && /^[\w-]+(\.[\w-]+)+/.test(url)) url = "https://" + url;
    if (!/^https?:\/\/\S+$/i.test(url)) { lnErr.hidden = false; lnUrl.focus(); return; }
    const text = lnText.value.replace(/[\[\]\n]/g, " ").trim();
    body.selectionStart = saved[0]; body.selectionEnd = saved[1];
    insertInto(body, text ? `[${text}](${url})` : url);
    panel.hidden = true;
  }
  $("lnInsert").addEventListener("click", insertLink);
  [lnText, lnUrl].forEach(el => el.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); insertLink(); }   // don't submit the whole form
    if (e.key === "Escape") { panel.hidden = true; body.focus(); }
  }));

  // ---- pictures: {picture:KEY} or {picture:KEY:<width %>:<left|center|right>}
  const picFile = $("picFile"), picStatus = $("picStatus"), pics = $("mailPics");
  const PIC_RE = /\{picture:([0-9a-f]{12})(?::(\d{1,3}))?(?::(left|center|right))?\}/g;
  const EMAIL_WIDTH = 640;
  $("addPic").addEventListener("click", () => { saved = [body.selectionStart, body.selectionEnd]; picFile.click(); });
  picFile.addEventListener("change", async () => {
    const file = picFile.files[0];
    if (!file) return;
    picStatus.innerHTML = '<span class="spin"></span> Uploading…';
    const data = new FormData();
    data.append("csrf_token", csrf);
    data.append("picture", file);
    try {
      const r = await fetch(window.PICTURE_UPLOAD, { method: "POST", body: data });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || "Upload failed.");
      body.selectionStart = saved[0]; body.selectionEnd = saved[1];
      const before = body.value.slice(0, saved[0]);
      // a picture sits on its own line, centred, at most the width of the email
      const img = new Image();
      img.src = window.PICTURE_URL.replace("KEY", d.key);
      await img.decode().catch(() => {});
      const pct = img.naturalWidth ? Math.max(10, Math.min(100, Math.round(img.naturalWidth / EMAIL_WIDTH * 20) * 5)) : 100;
      insertInto(body, (before && !before.endsWith("\n") ? "\n" : "") + `{picture:${d.key}:${pct}:center}\n`);
      picStatus.textContent = "";
    } catch (err) {
      picStatus.textContent = err.message || "Upload failed.";
    }
    picFile.value = "";
  });

  function setPicture(key, pct, align) {
    const re = new RegExp(`\\{picture:${key}(?::\\d{1,3})?(?::(?:left|center|right))?\\}`, "g");
    body.value = body.value.replace(re, `{picture:${key}:${pct}:${align}}`);
    body.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // one card per picture in the message: how it sits in the email, its size and position, and Remove
  let shownKeys = "";
  function showPictures(force) {
    const found = new Map();
    for (const m of body.value.matchAll(PIC_RE)) if (!found.has(m[1])) found.set(m[1], { pct: m[2] ? +m[2] : null, align: m[3] || "left" });
    const sig = JSON.stringify([...found]);
    if (sig === shownKeys && !force) return;
    shownKeys = sig;
    pics.replaceChildren(...[...found].map(([key, v]) => {
      const card = document.createElement("div");
      card.className = "piccard";
      const frame = document.createElement("div");
      frame.className = "picframe";
      const img = document.createElement("img");
      img.src = window.PICTURE_URL.replace("KEY", key); img.alt = "";
      frame.append(img);

      const controls = document.createElement("div");
      controls.className = "piccontrols";
      const sizeLbl = document.createElement("label");
      sizeLbl.className = "lbl";
      const sizeVal = document.createElement("b");
      sizeLbl.append("Size ", sizeVal);
      const range = document.createElement("input");
      range.type = "range"; range.min = 10; range.max = 100; range.step = 5;
      range.setAttribute("aria-label", "Picture size");
      const seg = document.createElement("div");
      seg.className = "seg alignseg";
      const name = "pa-" + key;
      [["left", "Left"], ["center", "Centre"], ["right", "Right"]].forEach(([val, label]) => {
        const l = document.createElement("label");
        l.innerHTML = `<input type="radio" name="${name}" value="${val}" form="noform"><span>${label}</span>`;
        seg.append(l);
      });
      const del = document.createElement("button");
      del.type = "button"; del.className = "btn sm o"; del.textContent = "Remove";
      del.addEventListener("click", () => {
        body.value = body.value.replace(new RegExp(`\\{picture:${key}(?::\\d{1,3})?(?::(?:left|center|right))?\\}\\n?`, "g"), "");
        body.dispatchEvent(new Event("input", { bubbles: true }));
      });
      controls.append(sizeLbl, range, seg, del);
      card.append(frame, controls);

      // a picture without a size shows at its own width, up to the email's width
      let pct = v.pct, align = v.align;
      const paint = () => {
        const shown = pct ?? Math.min(100, Math.round((img.naturalWidth || EMAIL_WIDTH) / EMAIL_WIDTH * 100));
        img.style.width = shown + "%";
        frame.style.textAlign = align;
        range.value = shown;
        sizeVal.textContent = shown + "%";
        seg.querySelectorAll("input").forEach(r => { r.checked = r.value === align; });
      };
      img.addEventListener("load", paint);
      paint();
      range.addEventListener("input", () => { pct = +range.value; paint(); setPicture(key, pct, align); });
      seg.addEventListener("change", (e) => { align = e.target.value; pct = +range.value; paint(); setPicture(key, pct, align); });
      return card;
    }));
  }
  body.addEventListener("input", () => showPictures(false));
  showPictures(true);

  // ---- Write / Preview, the preview made from the text as it is now (not yet saved)
  function previewTabs(writeId, previewId, writePaneId, previewPaneId, frameId, focusEl) {
    const tabWrite = $(writeId), tabPreview = $(previewId), writePane = $(writePaneId), previewPane = $(previewPaneId);
    const frame = $(frameId);
    function showTab(preview) {
      tabWrite.setAttribute("aria-selected", String(!preview));
      tabPreview.setAttribute("aria-selected", String(preview));
      writePane.hidden = preview;
      previewPane.hidden = !preview;
    }
    tabWrite.addEventListener("click", () => { showTab(false); if (focusEl) focusEl.focus(); });
    tabPreview.addEventListener("click", async () => {
      showTab(true);
      previewPane.classList.add("loading");
      const data = new FormData(form);
      data.delete("template");  // the certificate design file isn't needed for the preview
      try {
        const r = await fetch(tabPreview.dataset.url, { method: "POST", body: data });
        frame.srcdoc = await r.text();
      } catch (_) {
        frame.srcdoc = "<p style='font-family:sans-serif;padding:20px'>Couldn't load the preview. Check your connection and try again.</p>";
      }
      previewPane.classList.remove("loading");
    });
  }
  previewTabs("tabWrite", "tabPreview", "writePane", "previewPane", "mailFrame", body);
  previewTabs("doneTabWrite", "doneTabPreview", "doneWritePane", "donePreviewPane", "doneFrame", null);

  // ---- thank-you page samples
  document.querySelectorAll("[data-sample]").forEach(btn => btn.addEventListener("click", () => {
    const s = window.DONE_SAMPLES[+btn.dataset.sample];
    const fields = { dh: s.heading, dt: s.title, dm: s.message };
    const filled = Object.keys(fields).some(id => $(id).value.trim());
    if (filled && !confirm("Replace the heading, title and message with this sample?")) return;
    Object.entries(fields).forEach(([id, v]) => { $(id).value = v; });
    $("dm").focus();
    markDirty();
  }));

  // ---- certificate design: show the chosen file's name
  const tpl = $("tpl"), tplName = $("tplName");
  tpl.addEventListener("change", () => {
    if (tpl.files[0]) { tplName.textContent = tpl.files[0].name; tpl.closest(".dropzone").classList.add("chosen"); }
  });

  // ---- section menu: jump to a section, and show which one is on screen
  const links = [...document.querySelectorAll(".setnav a")];
  const sections = links.map(a => document.querySelector(a.getAttribute("href")));
  const mark = (id) => links.forEach(a => a.classList.toggle("on", a.getAttribute("href") === "#" + id));
  links.forEach(a => a.addEventListener("click", (e) => {
    e.preventDefault();
    const s = document.querySelector(a.getAttribute("href"));
    s.scrollIntoView({ behavior: "smooth", block: "start" });
    mark(s.id);
  }));
  function onScroll() {
    const line = 140;  // below the save bar
    let current = sections[0];
    sections.forEach(s => { if (s.getBoundingClientRect().top <= line) current = s; });
    if (window.innerHeight + window.scrollY >= document.body.scrollHeight - 4) current = sections[sections.length - 1];
    mark(current.id);
  }
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();
  // after saving with a mistake, go to the first box that needs fixing
  const firstErr = document.querySelector(".has-err");
  if (firstErr) firstErr.scrollIntoView({ block: "center" });

  // ---- unsaved changes
  const state = $("formState");
  let dirty = false, submitting = false;
  function markDirty() {
    if (dirty) return;
    dirty = true;
    state.textContent = "You have unsaved changes";
    state.classList.add("dirty");
  }
  form.addEventListener("input", (e) => { if (!e.target.form || e.target.form === form) markDirty(); });
  form.addEventListener("change", (e) => { if (e.target.name && e.target.form === form) markDirty(); });
  form.addEventListener("submit", () => { submitting = true; });
  window.addEventListener("beforeunload", (e) => {
    if (dirty && !submitting) { e.preventDefault(); e.returnValue = ""; }
  });
})();
