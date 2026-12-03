(function () {
  const $ = (id) => document.getElementById(id);
  const img = $("tpl"), box = $("box"), txt = $("txt"), guide = $("guide"), canvas = $("canvas");
  const fx = $("name_x"), fy = $("name_y"), fw = $("name_w");
  const size = $("size"), font = $("font"), color = $("color"), sample = $("sample");
  const st = { x: +fx.value, y: +fy.value, w: +fw.value };
  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const radio = (n) => (document.querySelector(`input[name="${n}"]:checked`) || {}).value;

  // what the page was saved with, to tell the admin when there are unsaved changes
  const saveState = $("saveState"), resetBtn = $("resetBtn"), sizeVal = $("sizeVal"), colorVal = $("colorVal");
  const designNow = () => [st.x.toFixed(4), st.y.toFixed(4), st.w.toFixed(4), (+size.value).toFixed(3),
    color.value.toLowerCase(), font.value, radio("name_align"), radio("name_case")].join("|");
  const savedState = designNow();
  const savedVals = { x: st.x, y: st.y, w: st.w, size: size.value, color: color.value, font: font.value,
    align: radio("name_align"), cas: radio("name_case") };
  const sizeWord = (v) => v < 0.045 ? "Small" : v < 0.075 ? "Medium" : v < 0.11 ? "Large" : "Extra large";
  function showState() {
    const dirty = designNow() !== savedState;
    saveState.textContent = dirty ? "You have unsaved changes" : "All changes saved";
    saveState.classList.toggle("dirty", dirty);
    resetBtn.disabled = !dirty;
    sizeVal.textContent = sizeWord(+size.value);
    colorVal.textContent = color.value.toUpperCase();
  }

  const small = new Set(["bin", "binti", "bt", "bte", "a/l", "a/p", "van", "von", "de", "da", "al"]);
  function applyCase(s, c) {
    s = s.replace(/\s+/g, " ").trim();
    if (c === "upper") return s.toUpperCase();
    if (c === "title") return s.split(" ").map((w, i) => (i && small.has(w.toLowerCase())) ? w.toLowerCase()
      : w.split("-").map(p => p.charAt(0).toUpperCase() + p.slice(1).toLowerCase()).join("-")).join(" ");
    return s;
  }

  // mirror the server: one line if it fits, otherwise two balanced lines (smaller), shrunk if still too wide
  const TWO_LINE_SCALE = 0.8, LINE_SPACING = 1.15;
  const ctx = document.createElement("canvas").getContext("2d");
  function nameLines(text, family, fs, maxW) {
    const measure = (s, px) => { ctx.font = `${px}px ${family}`; return ctx.measureText(s).width; };
    const width = measure(text, fs);
    if (width <= maxW) return [[text], fs];
    if (text.length < 2) return [[text], fs * maxW / width];
    const words = text.split(" "), cands = [];
    if (words.length > 1) for (let i = 1; i < words.length; i++) cands.push([words.slice(0, i).join(" "), words.slice(i).join(" ")]);
    else for (let i = 1; i < text.length; i++) cands.push([text.slice(0, i), text.slice(i)]);
    const worst = (p) => Math.max(measure(p[0], fs), measure(p[1], fs));
    const lines = cands.reduce((a, b) => (worst(b) < worst(a) ? b : a));
    const fs2 = fs * TWO_LINE_SCALE, widest = Math.max(...lines.map(s => measure(s, fs2)));
    return [lines, fs2 * Math.min(1, maxW / widest)];
  }

  function layout() {
    const W = img.clientWidth, H = img.clientHeight;
    if (!W || !H) return;
    const bw = st.w * W;
    const opt = font.options[font.selectedIndex];
    const family = `"${opt.dataset.css}", sans-serif`;
    const text = applyCase(sample.value || "Nur Aisyah binti Rahman", radio("name_case"));
    const [lines, fs] = nameLines(text, family, +size.value * H, bw);
    // like the server, a two-line name stays centred on the same spot: the box grows up and down equally
    const bh1 = Math.max(fs * 1.35, 18), extra = (lines.length - 1) * fs * LINE_SPACING;
    box.style.left = (st.x * W - bw / 2) + "px";
    box.style.top = (st.y * H - (bh1 + extra) / 2) + "px";
    box.style.width = bw + "px";
    box.style.height = (bh1 + extra) + "px";
    txt.style.fontFamily = family;
    txt.style.color = color.value;
    txt.style.textAlign = radio("name_align") || "center";
    txt.style.whiteSpace = "pre";
    txt.style.lineHeight = String(LINE_SPACING);
    txt.style.fontSize = fs + "px";
    txt.textContent = lines.join("\n");
    fx.value = st.x.toFixed(4); fy.value = st.y.toFixed(4); fw.value = st.w.toFixed(4);
    showState();
  }

  let drag = null;
  box.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    box.setPointerCapture(e.pointerId);
    drag = { mode: e.target.dataset.h || "move", sx: e.clientX, sy: e.clientY, x: st.x, y: st.y, w: st.w };
  });
  box.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const W = img.clientWidth, H = img.clientHeight;
    const dx = (e.clientX - drag.sx) / W, dy = (e.clientY - drag.sy) / H;
    if (drag.mode === "move") {
      st.x = clamp(drag.x + dx, 0.02, 0.98);
      st.y = clamp(drag.y + dy, 0.02, 0.98);
      const snap = Math.abs(st.x - 0.5) < 0.012;
      if (snap) st.x = 0.5;
      guide.style.display = snap ? "block" : "none";
    } else {
      const d = drag.mode === "r" ? dx : -dx;
      st.w = clamp(drag.w + d * 2, 0.08, 1);
    }
    layout();
  });
  const end = () => { drag = null; guide.style.display = "none"; };
  box.addEventListener("pointerup", end);
  box.addEventListener("pointercancel", end);

  box.addEventListener("keydown", (e) => {
    const step = e.shiftKey ? 0.02 : 0.003;
    const k = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[e.key];
    if (!k) return;
    e.preventDefault();
    st.x = clamp(st.x + k[0], 0.02, 0.98); st.y = clamp(st.y + k[1], 0.02, 0.98);
    layout();
  });

  document.querySelectorAll("#designForm input, #designForm select, #sample").forEach(el => {
    el.addEventListener("input", layout); el.addEventListener("change", layout);
  });
  window.addEventListener("resize", layout);
  if (img.complete) layout(); else img.addEventListener("load", layout);

  // font picker: each choice shows the sample name in that font, and the chosen one is ticked
  const picks = [...document.querySelectorAll(".fp-item")], current = $("fpCurrent");
  function markFont() {
    picks.forEach(p => p.setAttribute("aria-selected", p.dataset.key === font.value ? "true" : "false"));
    const on = picks.find(p => p.dataset.key === font.value);
    current.textContent = on ? on.dataset.label : "";
    return on;
  }
  function showSample() {
    const words = applyCase(sample.value || "Nur Aisyah binti Rahman", radio("name_case")).split(" ");
    picks.forEach(p => { p.querySelector(".fp-sample").textContent = words.slice(0, 2).join(" "); });
  }
  picks.forEach(p => p.addEventListener("click", () => {
    font.value = p.dataset.key;
    font.dispatchEvent(new Event("change"));
    markFont();
  }));
  $("fontpick").addEventListener("keydown", (e) => {  // arrow keys move between fonts
    const i = picks.indexOf(document.activeElement), d = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (i < 0 || !d) return;
    e.preventDefault();
    picks[clamp(i + d, 0, picks.length - 1)].focus();
  });
  sample.addEventListener("input", showSample);
  document.querySelectorAll('input[name="name_case"]').forEach(r => r.addEventListener("change", showSample));
  showSample();
  const chosen = markFont();
  if (chosen) $("fontpick").scrollTop = chosen.offsetTop - 40;  // only the list scrolls, not the page
  // each font in the list is downloaded only once it scrolls into view, not all of them up front
  const showFont = (p) => {
    const s = p.querySelector(".fp-sample");
    if (!s.style.fontFamily) s.style.fontFamily = `"${s.dataset.font}", sans-serif`;
  };
  if ("IntersectionObserver" in window) {
    const seen = new IntersectionObserver((entries) => entries.forEach(e => {
      if (e.isIntersecting) { showFont(e.target); seen.unobserve(e.target); }
    }), { root: $("fontpick"), rootMargin: "120px 0px" });
    picks.forEach(p => seen.observe(p));
  } else {
    picks.forEach(showFont);
  }
  // the name preview is measured in the chosen font, so redraw whenever a font finishes loading. (Not
  // document.fonts.load(): that downloads every file of the font, including the full .ttf fallback.)
  if (document.fonts) {
    document.fonts.addEventListener && document.fonts.addEventListener("loadingdone", layout);
    document.fonts.ready.then(layout);
  }

  $("fpDefault").addEventListener("click", (e) => {
    font.value = e.currentTarget.dataset.key;
    font.dispatchEvent(new Event("change"));
    const on = markFont();
    if (on) $("fontpick").scrollTop = on.offsetTop - 40;
  });

  $("pdfBtn").addEventListener("click", () => {
    const q = new URLSearchParams({
      name_x: fx.value, name_y: fy.value, name_w: fw.value, name_size: size.value,
      name_font: font.value, name_color: color.value, name_align: radio("name_align"),
      name_case: radio("name_case"), sample: sample.value
    });
    window.open(window.PDF_URL + "?" + q.toString(), "_blank");
  });

  // ---------------------------------------------------------------- help for first-time users
  const steps = [...document.querySelectorAll(".dstep")];
  const setStep = (n) => steps.forEach(b => b.classList.toggle("on", b.dataset.step === String(n)));
  setStep(1);
  steps.forEach(b => b.addEventListener("click", () => {
    const n = b.dataset.step;
    setStep(n);
    $("step" + n).scrollIntoView({ behavior: "smooth", block: "center" });
    if (n === "1") box.focus({ preventScroll: true });
    if (n === "3") $("pdfBtn").focus({ preventScroll: true });
  }));
  box.addEventListener("pointerdown", () => setStep(1));
  box.addEventListener("keydown", () => setStep(1));
  $("step2").addEventListener("input", () => setStep(2));
  $("step2").addEventListener("click", () => setStep(2));
  $("step3").addEventListener("focusin", () => setStep(3));

  // a hint on the name box until the admin has moved it once
  const hint = $("dragHint");
  let hintSeen = false;
  try { hintSeen = localStorage.getItem("certqr-drag-hint") === "1"; } catch (e) { /* storage blocked */ }
  hint.hidden = hintSeen;
  const hideHint = () => {
    hint.hidden = true;
    try { localStorage.setItem("certqr-drag-hint", "1"); } catch (e) { /* storage blocked */ }
  };
  box.addEventListener("pointerdown", hideHint);
  box.addEventListener("keydown", hideHint);

  // sample names: one short, one long enough to go onto two lines
  document.querySelectorAll(".chip").forEach(c => c.addEventListener("click", () => {
    sample.value = c.dataset.name;
    sample.dispatchEvent(new Event("input"));
  }));

  $("centreBtn").addEventListener("click", () => {
    st.x = 0.5;
    layout();
    guide.style.display = "block";
    setTimeout(() => { if (!drag) guide.style.display = "none"; }, 900);
  });

  const nudgeSize = (d) => {
    size.value = clamp(+size.value + d, +size.min, +size.max);
    size.dispatchEvent(new Event("input"));
  };
  $("sizeDown").addEventListener("click", () => nudgeSize(-0.004));
  $("sizeUp").addEventListener("click", () => nudgeSize(0.004));

  resetBtn.addEventListener("click", () => {
    st.x = savedVals.x; st.y = savedVals.y; st.w = savedVals.w;
    size.value = savedVals.size; color.value = savedVals.color; font.value = savedVals.font;
    document.querySelectorAll('input[name="name_align"]').forEach(r => { r.checked = r.value === savedVals.align; });
    document.querySelectorAll('input[name="name_case"]').forEach(r => { r.checked = r.value === savedVals.cas; });
    markFont(); showSample(); layout();
  });

  // ask before leaving the page with unsaved changes
  let submitting = false;
  $("designForm").addEventListener("submit", () => { submitting = true; });
  window.addEventListener("beforeunload", (e) => {
    if (!submitting && designNow() !== savedState) { e.preventDefault(); e.returnValue = ""; }
  });
  showState();
})();
