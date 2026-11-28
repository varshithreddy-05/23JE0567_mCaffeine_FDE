// PO Desk front end. A thin client: every rule and every check runs on the server.
// The UI only decides what to *show*; the API decides what is *allowed*.

// One login per TAB. The token lives in sessionStorage (this tab only; survives reloads, gone
// when the tab closes) and goes out as a Bearer header. No cookie: a cookie is shared by every
// tab, so a second login in another tab used to take this tab over while it still showed the
// first person's name. Now creator1 and approver1 can work side by side in one browser.
const TOKEN_KEY = 'po_desk_token';
let memToken = null;  // fallback when sessionStorage is blocked
function getToken() { try { return sessionStorage.getItem(TOKEN_KEY) || memToken; } catch (_) { return memToken; } }
function setToken(t) {
  memToken = t || null;
  try { if (t) sessionStorage.setItem(TOKEN_KEY, t); else sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
}

async function api(method, path, body) {
  const headers = {};
  const token = getToken();
  if (token) headers.Authorization = 'Bearer ' + token;
  let payload;
  if (body instanceof FormData) payload = body;
  else if (body !== undefined) { headers['Content-Type'] = 'application/json'; payload = JSON.stringify(body); }
  const r = await fetch(path, { method, headers, body: payload, credentials: 'omit' });
  let data = null;
  try { data = await r.json(); } catch (_) { /* empty body */ }
  if (!r.ok) {
    const e = new Error(data?.error?.message || `Request failed (${r.status})`);
    e.status = r.status; e.error = data?.error || {}; e.requestId = r.headers.get('X-Request-ID');
    throw e;
  }
  return data;
}

const IST = new Intl.DateTimeFormat('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: '2-digit',
  year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
const INR = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', minimumFractionDigits: 2, maximumFractionDigits: 4 });
const ACTIONS = { CREATED: 'Created', EDITED: 'Edited', SUBMITTED: 'Submitted for approval', RESUBMITTED: 'Resubmitted',
  APPROVED: 'Approved', REJECTED: 'Rejected', DOCUMENT_ATTACHED: 'New copy of the PDF attached' };
let lineKey = 0;

function poDesk() {
  return {
    user: null, view: 'loading', stats: {},
    login: { username: '', password: '', error: '', busy: false },
    list: { items: [], counts: {}, status: '', view: 'mine', loading: false },
    po: null, form: null, checks: null, issues: [], lowConf: [], dirty: false, saving: false,
    upload: { busy: false, error: '', dup: null, file: null, name: '', drag: false },
    reject: { open: false, reason: '' },
    pdf: { url: '', docId: null },
    toasts: [], _vt: null,

    async init() {
      window.addEventListener('hashchange', () => this.route());
      window.addEventListener('beforeunload', (e) => { if (this.dirty) { e.preventDefault(); e.returnValue = ''; } });
      // Coming back to this tab or window: show what changed meanwhile (e.g. Finance approved it
      // in another tab). 'focus' covers two windows side by side, where neither is ever hidden.
      let last = 0;
      const back = () => { if (Date.now() - last > 2000) { last = Date.now(); this.refreshView(); } };
      document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') back(); });
      window.addEventListener('focus', back);
      if (getToken()) {
        try { this.user = (await api('GET', '/api/auth/me')).user; } catch (_) { setToken(null); this.user = null; }
      }
      this.route();
    },

    // ------------------------------------------------------------ routing
    go(hash) { location.hash = hash; },
    async route() {
      if (!this.user) { this.view = 'login'; return; }
      const [path, query] = (location.hash.slice(1) || '/pos').split('?');
      const params = new URLSearchParams(query || '');
      this.refreshStats();
      if (path.startsWith('/po/')) { await this.openPo(path.slice(4)); return; }
      if (path === '/new' && this.user.roles.includes('creator')) {
        this.upload = { busy: false, error: '', dup: null, file: null, name: '', drag: false };
        this.view = 'new'; return;
      }
      const isC = this.user.roles.includes('creator'), isA = this.user.roles.includes('approver');
      this.list.view = params.get('view') || (isA && !isC ? 'queue' : 'mine');
      if (this.list.view === 'queue' && !isA) this.list.view = 'mine';
      this.list.status = '';
      this.view = 'list';
      await this.loadList();
    },

    // ------------------------------------------------------------ auth
    async doLogin() {
      this.login.busy = true; this.login.error = '';
      try {
        const r = await api('POST', '/api/auth/login', { username: this.login.username, password: this.login.password });
        setToken(r.token); this.user = r.user;
        this.login.password = '';
        if (!location.hash) location.hash = '#/pos'; else this.route();
      } catch (e) { this.login.error = e.message; }
      finally { this.login.busy = false; }
    },
    async doLogout() {
      try { await api('POST', '/api/auth/logout'); } catch (_) {}  // ends this tab's session only
      setToken(null);
      // Full reload: wipes every PO the last user had open from memory and the DOM (shared office PCs).
      this.dirty = false; location.replace('/');
    },
    handle(e) {
      if (e.status === 401) { setToken(null); this.user = null; this.view = 'login'; this.login.error = e.message; return; }
      this.toast(e.message, 'error');  // 500s already carry "share reference <request id>"
    },

    // ------------------------------------------------------------ lists
    async refreshStats() { try { this.stats = await api('GET', '/api/stats'); } catch (_) {} },
    async loadList() {
      this.list.loading = true;
      const q = new URLSearchParams({ view: this.list.view });
      if (this.list.status) q.set('status', this.list.status);
      try { const r = await api('GET', '/api/pos?' + q); this.list.items = r.items; this.list.counts = r.counts; }
      catch (e) { this.handle(e); }
      finally { this.list.loading = false; }
    },

    // ------------------------------------------------------------ upload
    async pickFile(file) {
      if (!file) return;
      this.upload.error = ''; this.upload.dup = null;
      if (!/\.pdf$/i.test(file.name) && file.type !== 'application/pdf') { this.upload.error = 'Please choose a PDF file.'; return; }
      if (file.size > 5 * 1024 * 1024) { this.upload.error = 'That file is larger than 5 MB.'; return; }
      this.upload.file = file; this.upload.name = file.name; this.upload.busy = true;
      const fd = new FormData(); fd.append('file', file);
      try {
        const po = await api('POST', '/api/pos/upload', fd);
        this.toast(po.document?.extraction?.readable ? 'PDF read - please review the details.' : 'Saved - please type the details from the PDF.', 'ok');
        this.go('#/po/' + po.id);
      } catch (e) {
        if (e.status === 401) return this.handle(e);
        this.upload.error = e.message;
        this.upload.dup = e.error?.issues?.[0]?.existing_po_id ? e.error.issues[0] : null;
      } finally { this.upload.busy = false; }
    },
    async attachToExisting() {
      const fd = new FormData(); fd.append('file', this.upload.file);
      this.upload.busy = true;
      try {
        const po = await api('POST', `/api/pos/${this.upload.dup.existing_po_id}/document`, fd);
        this.toast('New copy attached to ' + po.po_number, 'ok'); this.go('#/po/' + po.id);
      } catch (e) { this.upload.error = e.message; this.upload.dup = null; }
      finally { this.upload.busy = false; }
    },
    async createManual() {
      try { const po = await api('POST', '/api/pos', {}); this.go('#/po/' + po.id); } catch (e) { this.handle(e); }
    },

    // ------------------------------------------------------------ PO page
    async openPo(id) {
      this.pdf.docId = null;  // opening a PO always mints a fresh link (the last one may have expired)
      try { this.setPo(await api('GET', '/api/pos/' + id)); this.view = 'po'; window.scrollTo(0, 0); }
      catch (e) { this.handle(e); if (e.status === 404) this.go('#/pos'); }
    },
    async refreshView() {
      if (!this.user || this.saving) return;
      if (this.view === 'list') { this.refreshStats(); await this.loadList(); return; }
      // Never overwrite something the person is typing (unsaved edits, a half-written rejection).
      if (this.view !== 'po' || !this.po || this.dirty || this.reject.open) return;
      try {
        const p = await api('GET', '/api/pos/' + this.po.id);
        if (p.version !== this.po.version || p.history.length !== this.po.history.length) { this.setPo(p); this.refreshStats(); }
      } catch (e) { if (e.status === 401) this.handle(e); }
    },
    async loadPdf() {
      // An iframe can't send the Bearer header, so ask for a 60-second signed link (authorized server-side).
      const id = this.po.id;
      try { const r = await api('GET', `/api/pos/${id}/document/link`); if (this.po?.id === id) this.pdf.url = r.url; }
      catch (e) { if (e.status === 401) this.handle(e); else this.pdf.url = ''; }
    },
    async openPdfTab() {
      const w = window.open('', '_blank');  // opened now, inside the click, so pop-up blockers allow it
      try {
        const r = await api('GET', `/api/pos/${this.po.id}/document/link`);
        if (w) { w.opener = null; w.location.href = r.url; }
      } catch (e) { if (w) w.close(); this.handle(e); }
    },
    setPo(po) {
      const docId = po.document?.id || null;
      const newPdf = po.id !== this.po?.id || docId !== this.pdf.docId;  // a refresh of the same PO keeps the loaded PDF
      this.po = po; this.dirty = false; this.reject = { open: false, reason: '' };
      if (newPdf) { this.pdf = { url: '', docId }; if (docId) this.loadPdf(); }
      // Read-only viewers (approvers, locked POs) see amounts formatted ₹1,24,500.00; the form is
      // never sent back in that state. Editors get raw values they can type over.
      const ro = !po.permissions.can_edit;
      const money = (v) => (ro ? this.inr(v) : v || '');
      this.form = {
        po_number: po.po_number || '', po_date: po.po_date_display || '', vendor_name: po.vendor_name || '',
        document_total: money(po.document_total),
        line_items: po.line_items.map((li) => ({ ...li, unit_price: money(li.unit_price),
          line_total: money(li.line_total), _k: ++lineKey })),
      };
      if (po.permissions.can_edit && !this.form.line_items.length) this.addLine(false);
      this.applyChecks(po.checks);
      this.lowConf = po.document?.extraction?.low_confidence || [];
    },
    addLine(mark = true) {
      this.form.line_items.push({ sku: '', description: '', quantity: '', unit_price: '', line_total: '', _k: ++lineKey });
      if (mark) this.changed();
    },
    payload() {
      const clean = (v) => (v === null || v === undefined ? '' : String(v).trim());
      return {
        po_number: clean(this.form.po_number), po_date: clean(this.form.po_date), vendor_name: clean(this.form.vendor_name),
        document_total: clean(this.form.document_total),
        line_items: this.form.line_items.map(({ _k, ...li }) => Object.fromEntries(Object.entries(li).map(([k, v]) => [k, clean(v)]))),
      };
    },
    changed() {
      this.dirty = true;
      clearTimeout(this._vt);
      // Live checks come from the server's own rules (POST /api/validate) - no duplicated JS logic.
      this._vt = setTimeout(async () => {
        try { this.applyChecks(await api('POST', '/api/validate', { ...this.payload(), po_id: this.po.id })); }
        catch (e) { if (e.status === 401) this.handle(e); }
      }, 350);
    },
    applyChecks(c) { this.checks = c; this.issues = c?.issues || []; },
    get blocking() { return this.issues.some((i) => i.severity === 'error'); },
    issueFor(path) {
      const hits = this.issues.filter((i) => i.field === path);
      return hits.find((i) => i.severity === 'error') || hits[0];
    },
    cls(path) {
      const i = this.issueFor(path);
      if (i) return i.severity === 'error' ? 'bad' : 'warn';
      return this.lowConf.includes(path) && this.po.status !== 'APPROVED' ? 'lowconf' : '';
    },
    tip(path) {
      const i = this.issueFor(path);
      if (i) return i.message;
      return this.lowConf.includes(path) ? 'Read by OCR with low confidence - check it against the PDF' : '';
    },
    async save(quiet = false) {
      this.saving = true;
      try {
        const po = await api('PUT', '/api/pos/' + this.po.id, { ...this.payload(), version: this.po.version });
        this.setPo(po); if (!quiet) this.toast('Draft saved', 'ok');
        return true;
      } catch (e) {
        if (e.error?.issues) this.applyChecks({ ...this.checks, issues: e.error.issues });
        this.handle(e); return false;
      } finally { this.saving = false; }
    },
    async submit() {
      if (this.dirty && !(await this.save(true))) return;
      this.saving = true;
      try {
        this.setPo(await api('POST', `/api/pos/${this.po.id}/submit`, { version: this.po.version }));
        this.toast('Submitted to Finance for approval', 'ok'); this.refreshStats();
      } catch (e) {
        if (e.error?.issues) this.applyChecks({ ...this.checks, issues: e.error.issues });
        this.handle(e);
      } finally { this.saving = false; }
    },
    async approve() {
      const p = this.po;
      if (!confirm(`Approve ${p.po_number} for ${this.inr(p.document_total)} to ${p.vendor_name}?\n\nThis is final.`)) return;
      await this.decide('approve', {});
    },
    async doReject() { await this.decide('reject', { reason: this.reject.reason }); },
    async decide(what, body) {
      this.saving = true;
      try {
        this.setPo(await api('POST', `/api/pos/${this.po.id}/${what}`, { ...body, version: this.po.version }));
        this.toast(what === 'approve' ? 'PO approved' : 'PO rejected - the creator will see your reason on the PO', 'ok');
        this.refreshStats();
      } catch (e) {
        this.handle(e);
        if (e.status === 409) this.openPo(this.po.id);  // someone else got there first: show the truth
      } finally { this.saving = false; }
    },

    // ------------------------------------------------------------ format
    inr(v) { if (v === null || v === undefined || v === '') return '—'; const n = Number(v); return isNaN(n) ? v : INR.format(n); },
    when(ts) { return ts ? IST.format(new Date(ts)).replace(',', '') : ''; },
    cap(s) { return s ? s.charAt(0) + s.slice(1).toLowerCase() : ''; },
    methodLabel(m) { return { text_layer: 'Read from PDF text', ocr: 'Read by OCR', hybrid: 'Text + OCR', manual: 'Entered by hand' }[m] || m; },
    actionLabel(h) {
      let s = ACTIONS[h.action] || h.action;
      if (h.action === 'CREATED' && h.details?.source === 'upload') s += ` from ${h.details.file}`;
      return s;
    },
    fmtChange(field, v) {
      if (v === null || v === undefined) return '(empty)';
      return /total|price/.test(field) && !isNaN(Number(v)) ? this.inr(v) : v;
    },
    toast(text, kind = 'info') {
      const id = Math.random();
      this.toasts.push({ id, text, kind });
      setTimeout(() => { this.toasts = this.toasts.filter((t) => t.id !== id); }, kind === 'error' ? 7000 : 3500);
    },
  };
}
