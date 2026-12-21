/**
 * Меню «Настроить» Home Assistant - внутри панели.
 *
 * Владелец: «нам постоянно приходится пользоваться этим разделом… абсолютно
 * все с этого меню перенести в наш интерфейс, просто и понятно». Окно умеет:
 *   entity     - правка или добавление одной сущности устройства;
 *   remove     - удаление сущности (подтверждение здесь же, без системных окон);
 *   device     - адрес, ключ, протокол и прочее;
 *   flow       - шаги мастера: добавить устройство, учётная запись, замок.
 *
 * Поля приходят с сервера теми же схемами, что у мастера, поэтому рисовальщик
 * один на всё. Панель грузит модуль лениво и даёт ему ws(name, payload),
 * api(method, path, body), toast(text, bad) и onClose(changed).
 * Сверху - чистые функции: их проверяет node (tests/test_setup_menu_js.mjs).
 */

// ====================================================== чистые функции ==
// Порядок - как в списке «Что добавить»: сверху то, что добавляют чаще.
export const PLATFORM_LABELS = {
  switch: "Выключатель", light: "Свет", sensor: "Датчик с показанием", binary_sensor: "Датчик «да / нет»",
  climate: "Климат: кондиционер, термостат", cover: "Шторы, ворота", fan: "Вентилятор", select: "Выбор из списка",
  number: "Число", button: "Кнопка", lock: "Замок", remote: "Пульт ИК / RF", humidifier: "Увлажнитель",
  water_heater: "Водонагреватель", vacuum: "Пылесос", siren: "Сирена", alarm_control_panel: "Охранная панель",
};
export const platformOrder = (list) => {
  const known = Object.keys(PLATFORM_LABELS), at = (p) => (known.includes(p) ? known.indexOf(p) : known.length);
  return [...list].sort((a, b) => at(a) - at(b));
};
const OPTION_LABELS = {
  entity_category: { None: "Основная", config: "Настройка", diagnostic: "Диагностика" },
  state_class: {
    measurement: "Измерение", measurement_angle: "Измерение угла", total: "Итог", total_increasing: "Накопительный счётчик",
  },
  commands_set: {
    open_close_stop: "Открыть, закрыть, стоп", open_close_continue: "Открыть, закрыть, продолжить",
    on_off_stop: "Вкл., выкл., стоп", fz_zz_stop: "fz, zz, stop", zz_fz_stop: "zz, fz, stop",
    "1_2_3": "1, 2, 3", "1_2_0": "1, 2, 0",
  },
  positioning_mode: { none: "Без положения", position: "Мотор сообщает положение", timed: "По времени хода" },
  protocol_version: { auto: "Определить автоматически" },
  temperature_unit: { celsius: "°C", fahrenheit: "°F" },
  region: { eu: "Европа", us: "Америка", cn: "Китай", in: "Индия" },
};
const SECRET_FIELDS = new Set(["local_key", "client_secret"]);
const LIST_FIELDS = new Set(["selected_device", "templates"]);
// То, что нужно редко, уходит под «Ещё параметры».
const ADVANCED = new Set(["enable_debug", "scan_interval", "manual_dps_strings", "reset_dpids", "device_sleep_time",
  "node_id", "export_config"]);
const PRIMARY = new Set(["id", "friendly_name", "scaling", "offset", "unit_of_measurement", "device_class",
  "precision", "target_precision", "min_temperature", "max_temperature", "min_value", "max_value"]);

export function cleanLabel(text, name = "") {
  const t = String(text || "").replace(/^\(Необязательно\)\s*/i, "").replace(/[*`]/g, "")
    .replace(/\s*\(необязательно[^)]*\)/i, "").trim();
  return t || name;
}

export function kindOf(field) {
  const s = field.selector;
  if (s) {
    if (s.select) return s.select.multiple ? "multi" : LIST_FIELDS.has(field.name) ? "list" : "select";
    if (s.object) return "map";
    if (s.boolean) return "bool";
    if (s.number) return "float";
    return "text";
  }
  return { boolean: "bool", integer: "int", float: "float", select: "select", multi_select: "multi" }[field.type] || "text";
}

/** [{value, label}] - и у обычного списка, и у пар ядра, и у словаря. */
export function optionsOf(field) {
  const raw = field.selector?.select?.options ?? field.options ?? [];
  if (!Array.isArray(raw)) return Object.entries(raw).map(([value, label]) => ({ value, label: String(label) }));
  return raw.map((o) => Array.isArray(o) ? { value: String(o[0]), label: String(o[1]) }
    : typeof o === "object" ? { value: String(o.value), label: String(o.label) }
      : { value: String(o), label: String(o) });
}

export const isDpField = (field) => {
  const o = optionsOf(field);
  return o.length > 0 && o.every((x) => /^\d+$/.test(x.value) && x.label.startsWith(`${x.value} (`));
};

const short = (v) => { const t = typeof v === "string" ? v : JSON.stringify(v); return t.length > 24 ? `${t.slice(0, 24)}…` : t; };

/** «2 ( code: temp , value: 11 )» -> «2 · temp · сейчас 11». */
export function dpLabel(line, live = {}) {
  const dp = String(line).split(" ", 1)[0];
  const found = /code:\s*([^\s,)]+)/.exec(line)?.[1];
  const code = /^dp_\d+$/i.test(found || "") ? "" : found;
  const now = live[dp] !== undefined ? `сейчас ${short(live[dp])}` : "";
  return [dp, code, now].filter(Boolean).join(" · ");
}

export function initialValue(field, values = {}) {
  const has = values[field.name] !== undefined && values[field.name] !== null;
  const v = has ? values[field.name] : field.description?.suggested_value ?? field.default;
  switch (kindOf(field)) {
    case "bool": return v === true;
    case "multi": return Array.isArray(v) ? v.map(String) : [];
    case "map": return mapToRows(v);
    default: return v === undefined || v === null ? "" : String(v);
  }
}

// Значение словаря типизировано: "true" и true - разные вещи для устройства.
const literal = (v) => {
  if (typeof v !== "string") return JSON.stringify(v);
  return parseLiteral(v) === v ? v : JSON.stringify(v);
};
export function parseLiteral(text) {
  const t = String(text).trim();
  if (/^(true|false)$/.test(t)) return t === "true";
  if (/^-?(0|[1-9]\d*)(\.\d+)?$/.test(t)) return Number(t);
  if (/^(".*"|\[.*\]|\{.*\})$/s.test(t)) { try { return JSON.parse(t); } catch { return t; } }
  return t;
}
export function mapToRows(v) {
  if (!v || typeof v !== "object") return [];
  if (Array.isArray(v)) return v.map((x, i) => ({ key: String(i), value: literal(x), list: true }));
  return Object.entries(v).map(([key, x]) => ({ key, value: literal(x) }));
}
export function rowsToMap(rows) {
  const filled = rows.filter((r) => String(r.key).trim() !== "");
  if (filled.length && filled.every((r) => r.list)) return filled.map((r) => parseLiteral(r.value));
  return Object.fromEntries(filled.map((r) => [String(r.key).trim(), parseLiteral(r.value)]));
}

const num = (text) => Number(String(text).trim().replace(",", "."));

/** Поля формы -> то, что ждёт сервер. {payload, errors:{поле: текст}}. */
export function collect(fields, state) {
  const payload = {}, errors = {};
  for (const f of fields) {
    const kind = kindOf(f), v = state[f.name];
    if (kind === "bool") payload[f.name] = v === true;
    else if (kind === "multi") payload[f.name] = v || [];
    else if (kind === "map") payload[f.name] = rowsToMap(v || []);
    else {
      const t = String(v ?? "").trim();
      if (t === "") {
        if (f.required) errors[f.name] = "Заполните поле";
        // Очищенное имя - это тоже ответ: без него остались бы на прежнем.
        else if (f.name === "friendly_name") payload[f.name] = "";
        continue;
      }
      if (kind === "int" || kind === "float") {
        const n = num(t);
        if (!Number.isFinite(n) || (kind === "int" && !Number.isInteger(n))) {
          errors[f.name] = kind === "int" ? "Нужно целое число" : "Нужно число";
        } else if (f.valueMin !== undefined && n < f.valueMin) errors[f.name] = `Не меньше ${f.valueMin}`;
        else if (f.valueMax !== undefined && n > f.valueMax) errors[f.name] = `Не больше ${f.valueMax}`;
        else payload[f.name] = n;
      } else payload[f.name] = t;
    }
  }
  return { payload, errors };
}

/** Как показание выглядело бы при каждом множителе - выбирают верное глазами. */
export function scaleChoices(raw, offset, current, factors = [0.01, 0.1, 1, 10, 100]) {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw === 0) return [];
  const cur = Number.isFinite(current) && current !== 0 ? current : 1;
  const all = [...new Set([...factors, cur])].sort((a, b) => a - b);
  return all.map((k) => ({
    factor: k, on: k === cur,
    reading: Math.round((raw * k + (Number.isFinite(offset) ? offset : 0)) * 100) / 100,
  }));
}

export const showNumber = (n) => String(n).replace(".", ",");

/** Что показать сразу, а что убрать под «Ещё параметры». */
export function splitFields(fields, values = {}, { create = false, flow = false } = {}) {
  const top = [], more = [];
  for (const f of fields) {
    const v = values[f.name];
    const own = v !== undefined && v !== null && v !== "" && JSON.stringify(v) !== JSON.stringify(f.default)
      && !(typeof v === "object" && !Object.keys(v).length);
    const main = flow ? !ADVANCED.has(f.name)
      : !ADVANCED.has(f.name) && (f.required && f.name !== "entity_category" || PRIMARY.has(f.name) || own || (create && isDpField(f)));
    (main ? top : more).push(f);
  }
  return more.length <= 1 && !flow ? { top: fields, more: [] } : { top, more };
}

/** Подстановка {msg} и очистка разметки: окно показывает текст, не markdown. */
export const fill = (text, vars = {}) => String(text || "")
  .replace(/\{(\w+)\}/g, (_, k) => String(vars?.[k] ?? "")).replace(/`+/g, "").trim();

export function errorText(err) {
  if (err?.code === "unknown_command") return "Сервер ещё старой версии — перезапустите Home Assistant.";
  if (err === 3 || err?.code === 3) return "Пропала связь с Home Assistant. Проверьте сеть и попробуйте ещё раз.";
  const body = err?.body;
  if (body?.errors && typeof body.errors === "object") {
    const t = Object.values(body.errors).map(String).join("; ");
    if (t) return t;
  }
  return body?.message || err?.message || err?.error || (typeof err === "string" ? err : "") || "Неизвестная ошибка";
}

// =========================================================== интерфейс ==
const TAG = "bms-setup-menu";
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const text = (v) => esc(v).replace(/\n+/g, "<br>");
const btn = (label, act, kind = "", extra = "") =>
  `<button type="button" class="b ${kind}" data-act="${act}" ${extra}>${label}</button>`;

const CSS = `
:host{all:initial;color-scheme:light;display:block;position:fixed;inset:0;z-index:2147483000}
*{box-sizing:border-box}
.shade{position:absolute;inset:0;background:rgba(15,23,32,.45);display:grid;place-items:center;padding:20px;
  font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1F2A35;-webkit-text-size-adjust:100%}
.wrap{width:100%;max-width:600px;max-height:100%;background:#fff;border-radius:14px;display:flex;flex-direction:column;
  overflow:hidden;box-shadow:0 18px 60px rgba(15,23,32,.28)}
.bar{display:flex;align-items:center;gap:12px;padding:12px 8px 12px 20px;border-bottom:1px solid #E4E8EC;flex:none}
.ttl{flex:1;min-width:0}.h{font-size:16px;font-weight:650;margin:0;outline:none;overflow-wrap:anywhere}
.sub{font-size:13px;color:#5F6B77;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.x{width:44px;height:44px;border-radius:10px;border:0;background:transparent;color:#5F6B77;display:grid;place-items:center;cursor:pointer;flex:none}
.x:hover{background:#F2F5F8}
.body{padding:18px 20px;overflow-y:auto;overscroll-behavior:contain;display:flex;flex-direction:column;gap:16px;min-height:0}
.foot{display:flex;gap:10px;justify-content:flex-end;padding:12px 20px calc(12px + env(safe-area-inset-bottom));border-top:1px solid #E4E8EC;flex:none;flex-wrap:wrap}
.foot .left{margin-right:auto}
p{margin:0}.mut{color:#5F6B77;font-size:13px}
.f{display:flex;flex-direction:column;gap:6px;min-width:0}
.f>label,.lbl{font-weight:600;font-size:13.5px}
.in{width:100%;min-height:44px;padding:9px 12px;border:1px solid #C9D1D9;border-radius:9px;background:#fff;color:#1F2A35;font:inherit;font-size:16px}
select.in{padding-right:34px;-webkit-appearance:none;appearance:none;background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24'%3E%3Cpath d='M5 9l7 7 7-7' fill='none' stroke='%235F6B77' stroke-width='2.6' stroke-linecap='round'/%3E%3C/svg%3E") no-repeat right 12px center}
.in[aria-invalid=true]{border-color:#DE2F44}
.ferr{color:#C0202F;font-size:13px}
.err{border-left:3px solid #DE2F44;padding:4px 0 4px 10px;color:#A51B29}
.note{border-left:3px solid #006FFF;padding:4px 0 4px 10px}
.b{min-height:44px;padding:9px 16px;border-radius:9px;border:1px solid #C9D1D9;background:#fff;color:#1F2A35;font:inherit;font-weight:600;cursor:pointer;touch-action:manipulation}
.b:hover{background:#F6F8FA}
.b.pri{background:#006FFF;border-color:#006FFF;color:#fff}.b.pri:hover{background:#0062E0}
.b.dan{border-color:#F0B9C0;color:#C0202F}.b.dan.pri{background:#C0202F;border-color:#C0202F;color:#fff}
.b.link{border-color:transparent;color:#0062E0;padding:9px 6px}
.b:disabled,.in:disabled{opacity:.5;cursor:not-allowed}
button:focus-visible,.in:focus-visible,summary:focus-visible,input:focus-visible{outline:3px solid #8DBBFF;outline-offset:1px}
.sw{display:flex;align-items:center;gap:12px;min-height:44px;cursor:pointer;font-weight:600;font-size:13.5px}
.sw input,.opt input{width:20px;height:20px;margin:0;accent-color:#006FFF;flex:none}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{min-height:44px;padding:8px 14px;border-radius:9px;border:1px solid #C9D1D9;background:#fff;color:#1F2A35;font:inherit;font-size:16px;font-weight:650;cursor:pointer;font-variant-numeric:tabular-nums}
.chip[aria-pressed=true]{border-color:#006FFF;background:#EAF3FF;box-shadow:inset 0 0 0 1px #006FFF}
.card{border:1px solid #E4E8EC;border-radius:11px;padding:14px;display:flex;flex-direction:column;gap:10px;background:#FAFBFC}
.menu{display:flex;flex-direction:column;gap:8px}
.menu .b{display:flex;align-items:center;justify-content:space-between;gap:12px;text-align:left;min-height:52px;width:100%}
.menu .b::after{content:"";width:8px;height:8px;border-right:2px solid #98A2AC;border-top:2px solid #98A2AC;transform:rotate(45deg);flex:none}
.list{border:1px solid #E4E8EC;border-radius:11px;max-height:46vh;overflow-y:auto}
.opt{display:flex;align-items:center;gap:12px;min-height:48px;padding:8px 14px;border-top:1px solid #EEF1F4;cursor:pointer}
.opt:first-child{border-top:0}.opt:hover{background:#F6F8FA}.opt span{min-width:0;overflow-wrap:anywhere}
.kv{display:grid;grid-template-columns:1fr 1fr 44px;gap:8px}
.kv .x{border:1px solid #E4E8EC}
summary{cursor:pointer;font-weight:600;min-height:44px;display:flex;align-items:center;color:#0062E0}
summary::-webkit-details-marker{display:none}
details>.in-d{display:flex;flex-direction:column;gap:16px;padding-top:6px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
@media (max-width:640px){
  .shade{padding:0;place-items:stretch}.wrap{max-width:none;border-radius:0;padding-top:env(safe-area-inset-top)}
  .foot .b{flex:1 1 40%}.foot .left{margin-right:0}
}`;

const SHELL = `<style>${CSS}</style>
<div class="shade"><div class="wrap" role="dialog" aria-modal="true" aria-labelledby="t">
  <div class="bar"><div class="ttl"><h2 class="h" id="t" tabindex="-1"></h2><div class="sub" id="s"></div></div>
    <button type="button" class="x" data-act="close" aria-label="Закрыть">
      <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg>
    </button></div>
  <div class="body" id="c"></div><div class="foot" id="f"></div>
</div></div><div class="sr" role="status" aria-live="polite" id="sr"></div>`;

const FLOW = "config/config_entries/options/flow";
// Действие в этих шагах - это связь с устройством или облаком: ждать секунды.
const BUSY_TEXT = {
  configure_device: "Проверяю связь с устройством…", configure_cloud: "Проверяю учётную запись…",
  add_device: "Готовлю устройство…",
};

function defineOverlay() {
  if (customElements.get(TAG)) return;
  customElements.define(TAG, class extends HTMLElement {
    setup(o) {
      this.o = o;
      Object.assign(this, { view: "loading", loading: "Загрузка…", form: null, state: {}, errors: {}, err: "", busy: "",
        dirty: false, changed: false, closed: false, labels: {}, platforms: [], flow: null, more: false, filter: "" });
    }

    connectedCallback() {
      if (this.shadowRoot) return;
      this._back = this.o.returnFocus || null;
      const root = this.attachShadow({ mode: "open" });
      root.innerHTML = SHELL;
      this.$ = (id) => root.getElementById(id);
      root.addEventListener("click", (e) => this.onClick(e));
      root.addEventListener("input", (e) => this.onInput(e));
      root.addEventListener("change", (e) => this.onInput(e));
      root.addEventListener("toggle", (e) => { if (e.target.tagName === "DETAILS") this.more = e.target.open; }, true);
      root.addEventListener("keydown", (e) => this.onKey(e));
      this.render();
      this.start();
    }

    disconnectedCallback() { this.finish(); }

    // ------------------------------------------------------------ запуск --
    async start() {
      try {
        const info = await this.o.ws("setup/labels");
        this.labels = info.labels || {}; this.platforms = platformOrder(info.platforms || []);
        const m = this.o.mode;
        if (m === "entity" && !this.o.platform) return this.show("platform");
        if (m === "entity") return await this.openEntity();
        if (m === "device") return await this.openDevice();
        if (m === "remove") return this.show("remove");
        if (this.o.entries?.length > 1 && !this.o.entryId) return this.show("entries");
        this.o.entryId ||= this.o.entries?.[0]?.entry_id;
        return await this.startFlow();
      } catch (err) { this.fail(err); }
    }

    fail(err) { if (!this.closed) { this.err = errorText(err); this.busy = ""; this.show("fatal"); } }
    show(view) { if (this.closed) return; this.view = view; this.render(true); }
    load(t) { this.loading = t; this.show("loading"); }

    setForm(fields, values, split) {
      this.form = { fields, values, ...split };
      this.state = Object.fromEntries(fields.map((f) => [f.name, initialValue(f, values)]));
      this.errors = {}; this.err = ""; this.dirty = false; this.more = false; this.filter = "";
    }

    async openEntity() {
      this.load("Открываю настройки…");
      const r = await this.o.ws("setup/entity_form",
        { device_id: this.o.deviceId, platform: this.o.platform, dp: this.o.dp ?? null });
      this.info = r;
      this.setForm(r.fields, r.values, splitFields(r.fields, r.values, { create: this.o.dp == null }));
      this.show("form");
    }

    async openDevice() {
      this.load("Открываю настройки…");
      const r = await this.o.ws("setup/device_form", { device_id: this.o.deviceId });
      this.info = r;
      this.setForm(r.fields, r.values, splitFields(r.fields, r.values, { flow: true }));
      this.state.__key = ""; this.state.__cloud = r.newer_key_in_cloud;
      this.show("form");
    }

    // ------------------------------------------------------------- мастер --
    async startFlow() {
      this.load(this.o.step === "add_device" ? "Ищу устройства в сети и в учётной записи…" : "Загрузка…");
      const r = await this.o.api("POST", FLOW, { handler: this.o.entryId, show_advanced_options: false });
      if (this.closed) { this.dropFlow(r.flow_id); return undefined; }
      this.flow = r;
      if (this.o.step && r.type === "menu") {
        if (!this.menuOptions(r).includes(this.o.step)) {
          this.err = this.o.step === "add_cloud_lock"
            ? "Облачный замок работает через учётную запись Tuya. Сначала подключите её." : "Этот раздел сейчас недоступен.";
          return this.show("fatal");
        }
        return this.send({ next_step_id: this.o.step }, true);
      }
      return this.accept(r);
    }

    menuOptions(r) { return Array.isArray(r.menu_options) ? r.menu_options : Object.keys(r.menu_options || {}); }

    dropFlow(id = this.flow?.flow_id) {
      this.flow = null;
      // Брошенный мастер остался бы висеть в Home Assistant до перезапуска.
      if (id) Promise.resolve(this.o.api("DELETE", `${FLOW}/${id}`)).catch(() => {});
    }

    async send(body, first = false) {
      if (!first) { this.busy = BUSY_TEXT[this.flow.step_id] || "Подождите…"; this.err = ""; this.errors = {}; this.render(); }
      try {
        const r = await this.o.api("POST", `${FLOW}/${this.flow.flow_id}`, body);
        this.busy = "";
        if (this.closed) return undefined;
        return this.accept(r);
      } catch (err) {
        this.busy = "";
        if (first || err?.status_code === 404) return this.fail(err);
        this.err = errorText(err);
        return this.render();
      }
    }

    accept(r) {
      if (r.type === "create_entry") { this.flow = null; this.changed = true; return this.done("Сохранено"); }
      if (r.type === "abort") {
        this.flow = null;
        this.err = fill(this.labels[`abort.${r.reason}`] || r.reason, r.description_placeholders);
        return this.show("fatal");
      }
      this.flow = r;
      if (r.type === "menu") return this.show("menu");
      const kept = this.state, same = this.form && this.form.step === r.step_id && Object.keys(r.errors || {}).length;
      this.setForm(r.data_schema || [], {}, splitFields(r.data_schema || [], {}, { flow: true }));
      this.form.step = r.step_id;
      // Отказ по одному полю не должен стирать остальные.
      if (same) this.state = { ...this.state, ...kept };
      for (const [name, code] of Object.entries(r.errors || {})) {
        const t = fill(this.labels[`error.${code}`] || code, r.description_placeholders);
        if (name === "base") this.err = t; else this.errors[name] = t;
      }
      return this.show("form");
    }

    // --------------------------------------------------------- отрисовка --
    heading() {
      const o = this.o, m = o.mode;
      if (this.view === "ask-close") return ["Закрыть без сохранения?", o.name];
      if (m === "entity") return [o.dp == null ? "Новая сущность" : (o.name || "Сущность"), [o.device, PLATFORM_LABELS[o.platform]].filter(Boolean).join(" · ")];
      if (m === "remove") return ["Удалить сущность?", o.device];
      if (m === "device") return ["Изменить устройство", o.name];
      const step = this.flow?.step_id && this.flow.step_id !== "init" ? this.flow.step_id : o.step;
      return [cleanLabel(this.labels[`step.${step}.title`] || "Настройка"), o.entries?.length > 1
        ? o.entries.find((e) => e.entry_id === o.entryId)?.title || "" : ""];
    }

    render(focus = false) {
      if (!this.shadowRoot) return;
      const [t, s] = this.heading();
      this.$("t").textContent = t || ""; this.$("s").textContent = s || "";
      const { body, foot } = this.parts();
      const scroll = this.$("c").scrollTop;
      const active = this.shadowRoot.activeElement?.dataset?.key;
      this.$("c").innerHTML = body; this.$("f").innerHTML = foot; this.$("f").hidden = !foot;
      this.$("f").style.display = foot ? "" : "none";
      if (focus) { this.$("c").scrollTop = 0; this.$("t").focus(); return; }
      this.$("c").scrollTop = scroll;
      if (active) this.shadowRoot.querySelector(`[data-key="${CSS_ESC(active)}"]`)?.focus();
    }

    parts() {
      const v = this.view, o = this.o, off = this.busy ? "disabled" : "";
      const error = this.err ? `<p class="err" role="alert">${text(this.err)}</p>` : "";
      if (v === "loading") return { body: `<p class="mut">${esc(this.loading)}</p>`, foot: "" };
      if (v === "fatal") return { body: error, foot: btn("Закрыть", "close-now", "pri") };
      if (v === "ask-close") {
        return { body: "<p>Изменения не сохранены и пропадут.</p>",
          foot: `${btn("Вернуться", "keep")}${btn("Закрыть без сохранения", "close-now", "dan")}` };
      }
      if (v === "entries") {
        return { body: `<p>В какую запись интеграции?</p><div class="menu">${o.entries.map((e) =>
          btn(esc(e.title), "entry", "", `data-v="${esc(e.entry_id)}"`)).join("")}</div>`, foot: "" };
      }
      if (v === "platform") {
        return { body: `<p>Что добавить?</p><div class="menu">${this.platforms.map((p) =>
          btn(esc(PLATFORM_LABELS[p] || p), "platform", "", `data-v="${esc(p)}"`)).join("")}</div>`, foot: "" };
      }
      if (v === "remove") {
        return { body: `<p>«${esc(o.name)}» исчезнет из Home Assistant вместе с историей, из комнат, панелей и автоматизаций.</p>${error}`,
          foot: `${btn("Отмена", "close-now", "", off)}${btn(this.busy || "Удалить", "remove-go", "dan pri", off)}` };
      }
      if (v === "menu") {
        const step = this.flow.step_id, own = Array.isArray(this.flow.menu_options) ? {} : this.flow.menu_options;
        const about = fill(this.labels[`step.${step}.description`], this.flow.description_placeholders);
        return { body: `${about ? `<p>${text(about)}</p>` : ""}${error}<div class="menu">${this.menuOptions(this.flow).map((x) =>
          btn(esc(cleanLabel(this.labels[`step.${step}.menu_options.${x}`] || own[x], x)), "next", "", `data-v="${esc(x)}" ${off}`)).join("")}</div>
          ${this.busy ? `<p class="mut">${esc(this.busy)}</p>` : ""}`, foot: "" };
      }
      return this.formParts(error, off);
    }

    formParts(error, off) {
      const o = this.o, form = this.form, flow = o.mode === "flow";
      const about = flow ? fill(this.labels[`step.${form.step}.description`], this.flow?.description_placeholders) : "";
      const bad = form.more.some((f) => this.errors[f.name]);
      const extra = o.mode === "device" ? this.keyFields(off) : "";
      const body = `${about ? `<p class="mut">${text(about)}</p>` : ""}${error}
        ${form.top.map((f) => this.field(f, off)).join("")}${extra}
        ${form.more.length ? `<details ${this.more || bad ? "open" : ""}><summary>Ещё параметры</summary>
          <div class="in-d">${form.more.map((f) => this.field(f, off)).join("")}</div></details>` : ""}`;
      const del = o.mode === "entity" && o.dp != null && !this.info?.last
        ? btn("Удалить", "remove-ask", "dan left", off) : "";
      return { body, foot: `${del}${btn("Отмена", "close", "", off)}${btn(esc(this.busy) || (flow ? "Продолжить" : "Сохранить"), "submit", "pri", off)}` };
    }

    keyFields(off) {
      const i = this.info;
      return `${i.children ? `<p class="mut">Новый адрес запишется и устройствам за этим хабом: ${i.children}.</p>` : ""}
        ${i.newer_key_in_cloud ? `<label class="sw"><input type="checkbox" data-f="__cloud" data-key="__cloud" ${this.state.__cloud ? "checked" : ""} ${off}>
          Взять новый ключ из учётной записи Tuya</label>` : ""}
        <div class="f"><label for="f-key">Новый Local Key</label>
          <input class="in" id="f-key" data-f="__key" data-key="__key" type="password" autocomplete="new-password" value="${esc(this.state.__key)}" ${off}>
          <span class="mut">${i.has_key ? "Пусто — останется прежний ключ." : "Ключ ещё не задан."}</span></div>`;
    }

    label(f) {
      const step = this.o.mode === "flow" ? this.form.step : this.o.mode === "device" ? "configure_device" : "configure_entity";
      const own = { id: "Датапоинт (DP)", friendly_name: this.o.mode === "entity" ? "Название" : "", scaling: "Множитель",
        offset: "Поправка (прибавить)", precision: "Показание температуры", target_precision: "Заданная температура: точность", device_class: "Что измеряет", entity_category: "Где показывать",
        enable_debug: "Подробный журнал этого устройства" }[f.name];
      return own || cleanLabel(this.labels[`step.${step}.data.${f.name}`], f.name);
    }

    help(f) {
      const step = this.o.mode === "flow" ? this.form.step : "configure_entity";
      // «Подробнее о классах…» - обрывок ссылки на справку, без неё пусто.
      if (this.o.mode === "device" || ["device_class", "state_class"].includes(f.name)) return "";
      return fill(this.labels[`step.${step}.data_description.${f.name}`]);
    }

    optionLabel(f, x) {
      if (isDpField(f)) return dpLabel(x.label, this.info?.live);
      if (f.name === "device_class") return this.info?.device_classes?.[x.value] || x.label;
      return OPTION_LABELS[f.name]?.[x.value] || x.label;
    }

    field(f, off) {
      const kind = kindOf(f), v = this.state[f.name], id = `f-${esc(f.name)}`, label = esc(this.label(f));
      const e = this.errors[f.name], help = this.help(f);
      const tail = `${help ? `<span class="mut">${text(help)}</span>` : ""}${e ? `<span class="ferr" id="${id}-e">${esc(e)}</span>` : ""}`;
      const at = `data-f="${esc(f.name)}" data-key="${esc(f.name)}" ${e ? `aria-invalid="true" aria-describedby="${id}-e"` : ""} ${off}`;
      if (kind === "bool") {
        return `<div class="f"><label class="sw"><input type="checkbox" ${at} ${v ? "checked" : ""}>${label}</label>${tail}</div>`;
      }
      if (kind === "multi") {
        return `<div class="f" role="group" aria-label="${label}"><span class="lbl">${label}</span><div class="list">${optionsOf(f).map((x) =>
          `<label class="opt"><input type="checkbox" data-multi="${esc(f.name)}" value="${esc(x.value)}" ${v.includes(x.value) ? "checked" : ""} ${off}><span>${esc(x.label)}</span></label>`).join("")}</div>${tail}</div>`;
      }
      if (kind === "list") return this.listField(f, label, v, tail, off);
      if (kind === "map") return this.mapField(f, label, v, tail, off);
      if (kind === "select") {
        const opts = optionsOf(f), known = opts.some((x) => x.value === v);
        return `<div class="f"><label for="${id}">${label}</label><select class="in" id="${id}" ${at}>
          ${!f.required || !known ? `<option value="" ${v === "" ? "selected" : ""}>— не задано —</option>` : ""}
          ${v !== "" && !known ? `<option value="${esc(v)}" selected>${esc(v)}</option>` : ""}
          ${opts.map((x) => `<option value="${esc(x.value)}" ${x.value === v ? "selected" : ""}>${esc(this.optionLabel(f, x))}</option>`).join("")}
          </select>${tail}${this.chips(f)}</div>`;
      }
      const secret = SECRET_FIELDS.has(f.name);
      const input = `<input class="in" id="${id}" ${at} value="${esc(v)}" ${secret ? `type="password" autocomplete="new-password"` : `type="text" autocomplete="off"`}
        ${kind === "int" ? `inputmode="numeric"` : kind === "float" ? `inputmode="text"` : ""} ${f.name === "scaling" ? `placeholder="1"` : f.name === "offset" ? `placeholder="0"` : ""}>`;
      return `<div class="f">${this.chips(f)}<label for="${id}">${label}</label>${input}${tail}</div>`;
    }

    /** «Датчик показывает 1,1 вместо 11»: выбирают верное показание, множитель ставится сам. */
    chips(f) {
      if (this.o.mode !== "entity") return "";
      const st = this.state, live = this.info?.live || {};
      const dp = { scaling: this.o.dp ?? st.id, precision: st.current_temperature_dp, target_precision: st.target_temperature_dp }[f.name];
      if (dp === undefined || dp === "") return "";
      const raw = live[String(dp)], scaling = f.name === "scaling";
      const list = scaleChoices(raw, scaling ? num(st.offset || 0) : 0, num(st[f.name] || (scaling ? 1 : 0.1)),
        scaling ? undefined : optionsOf(f).map((x) => Number(x.value)));
      if (!list.length) return "";
      const unit = scaling ? st.unit_of_measurement : "°";
      return `<div class="card"><span class="lbl" id="ch-${f.name}">Какое показание верное?</span>
        <div class="chips" role="group" aria-labelledby="ch-${f.name}">${list.map((x) =>
          `<button type="button" class="chip" data-act="scale" data-f="${f.name}" data-v="${x.factor}" data-key="ch-${f.name}-${x.factor}" aria-pressed="${x.on}">${showNumber(x.reading)}${unit ? ` ${esc(unit)}` : ""}</button>`).join("")}</div>
        <span class="mut">Устройство сейчас передаёт ${showNumber(raw)}.</span></div>`;
    }

    listField(f, label, v, tail, off) {
      const q = this.filter.toLowerCase(), all = optionsOf(f);
      const shown = all.filter((x) => !q || x.label.toLowerCase().includes(q) || x.value === v);
      return `<div class="f"><span class="lbl" id="l-${esc(f.name)}">${label}</span>
        ${all.length > 8 ? `<input class="in" type="search" data-search="1" data-key="search" placeholder="Поиск по названию или адресу" aria-label="Поиск" value="${esc(this.filter)}">` : ""}
        <div class="list" role="radiogroup" aria-labelledby="l-${esc(f.name)}">${shown.map((x) =>
          `<label class="opt"><input type="radio" name="${esc(f.name)}" data-f="${esc(f.name)}" value="${esc(x.value)}" ${x.value === v ? "checked" : ""} ${off}><span>${esc(x.label)}</span></label>`).join("")
          || `<p class="opt mut">Ничего не найдено</p>`}</div>${tail}</div>`;
    }

    mapField(f, label, rows, tail, off) {
      return `<div class="f" role="group" aria-label="${label}"><span class="lbl">${label}</span>
        ${rows.map((r, i) => `<div class="kv">
          <input class="in" data-row="${esc(f.name)}" data-i="${i}" data-p="key" data-key="${esc(f.name)}-${i}-k" aria-label="${label}, строка ${i + 1}: что" value="${esc(r.key)}" ${r.list ? "disabled" : off}>
          <input class="in" data-row="${esc(f.name)}" data-i="${i}" data-p="value" data-key="${esc(f.name)}-${i}-v" aria-label="${label}, строка ${i + 1}: значение" value="${esc(r.value)}" ${off}>
          <button type="button" class="x" data-act="row-del" data-f="${esc(f.name)}" data-i="${i}" aria-label="Убрать строку ${i + 1}" ${off}>
            <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg></button></div>`).join("")}
        <div>${btn("Добавить строку", "row-add", "link", `data-f="${esc(f.name)}" ${off}`)}</div>${tail}</div>`;
    }

    // ----------------------------------------------------------- события --
    onInput(e) {
      const t = e.target, d = t.dataset;
      if (d.search) { if (e.type === "input") { this.filter = t.value; this.render(); } return; }
      if (d.multi) {
        const set = new Set(this.state[d.multi]);
        t.checked ? set.add(t.value) : set.delete(t.value);
        this.state[d.multi] = [...set]; this.dirty = true; return;
      }
      if (d.row) { this.state[d.row][Number(d.i)][d.p] = t.value; this.dirty = true; return; }
      if (!d.f) return;
      this.state[d.f] = t.type === "checkbox" ? t.checked : t.value;
      this.dirty = true;
      delete this.errors[d.f];
      // Показания-подсказки зависят от этих полей; остальным перерисовка ни к чему.
      if (e.type === "change" && ["scaling", "offset", "unit_of_measurement", "precision", "target_precision",
        "current_temperature_dp", "target_temperature_dp", "id"].includes(d.f)) this.render();
    }

    onKey(e) {
      if (e.key === "Escape") { e.stopPropagation(); if (!this.busy) this.askClose(); return; }
      if (e.key === "Enter" && e.target.tagName === "INPUT" && !["checkbox", "search"].includes(e.target.type) && this.view === "form") {
        e.preventDefault(); this.submit(); return;
      }
      if (e.key !== "Tab") return;
      const all = [...this.shadowRoot.querySelectorAll("button,input,select,summary")]
        .filter((x) => !x.disabled && x.getClientRects().length);
      if (!all.length) return;
      const at = all.indexOf(this.shadowRoot.activeElement);
      if (e.shiftKey && at <= 0) { e.preventDefault(); all.at(-1).focus(); }
      else if (!e.shiftKey && at === all.length - 1) { e.preventDefault(); all[0].focus(); }
    }

    onClick(e) {
      const el = e.target.closest?.("[data-act]");
      if (!el || el.disabled) return undefined;
      const a = el.dataset.act, v = el.dataset.v, f = el.dataset.f;
      if (a === "close") return this.busy ? undefined : this.askClose();
      if (a === "close-now") return this.finish();
      if (a === "keep") return this.show("form");
      if (a === "entry") { this.o.entryId = v; return this.startFlow().catch((err) => this.fail(err)); }
      if (a === "platform") { this.o.platform = v; return this.openEntity().catch((err) => this.fail(err)); }
      if (a === "next") return this.send({ next_step_id: v });
      if (a === "scale") { this.state[f] = v; this.dirty = true; return this.render(); }
      if (a === "row-add") { this.state[f].push({ key: "", value: "" }); this.dirty = true; return this.render(); }
      if (a === "row-del") { this.state[f].splice(Number(el.dataset.i), 1); this.dirty = true; return this.render(); }
      if (a === "remove-ask") { this.o.mode = "remove"; this.err = ""; return this.show("remove"); }
      if (a === "remove-go") return this.run("Удаляю…", "setup/entity_remove",
        { device_id: this.o.deviceId, platform: this.o.platform, dp: String(this.o.dp) }, () => "Сущность удалена");
      if (a === "submit") return this.submit();
      return undefined;
    }

    submit() {
      if (this.busy) return undefined;
      if (!this.dirty && (this.o.mode === "device" ? !this.state.__cloud : this.o.mode === "entity" && this.o.dp != null)) return this.finish();
      const { payload, errors } = collect(this.form.fields, this.state);
      if (Object.keys(errors).length) {
        this.errors = errors; this.render();
        this.shadowRoot.querySelector("[aria-invalid=true]")?.focus();
        return undefined;
      }
      const o = this.o;
      if (o.mode === "flow") return this.send(payload);
      if (o.mode === "device") {
        return this.run("Сохраняю…", "setup/device_save", { device_id: o.deviceId, values: payload,
          new_key: this.state.__key || null, use_cloud_key: !!this.state.__cloud }, () => "Сохранено, устройство подключается заново");
      }
      return this.run("Сохраняю…", "setup/entity_save",
        { device_id: o.deviceId, platform: o.platform, dp: o.dp ?? null, values: payload },
        (r) => (r.changed === false ? "Изменений не было" : "Сохранено"));
    }

    async run(busy, type, payload, say) {
      this.busy = busy; this.err = ""; this.render();
      try {
        const r = await this.o.ws(type, payload);
        this.busy = ""; this.changed = r?.changed !== false;
        this.done(say(r));
      } catch (err) {
        this.busy = ""; this.err = errorText(err); this.render();
        this.$("c").scrollTop = 0;
      }
    }

    done(message) { if (!this.closed) { this.o.toast?.(message); this.finish(); } }
    askClose() { return this.view === "form" && this.dirty ? this.show("ask-close") : this.finish(); }

    close() { this.finish(); }
    finish() {
      if (this.closed) return;
      this.closed = true;
      if (this.flow) this.dropFlow();
      this.remove();
      this._back?.focus?.();
      this.o.onClose?.(this.changed);
    }
  });
}

const CSS_ESC = (v) => (globalThis.CSS?.escape ? CSS.escape(v) : String(v).replace(/["\\]/g, "\\$&"));

export function openSetup(opts) {
  defineOverlay();
  const el = document.createElement(TAG);
  el.setup(opts);
  (opts.mount || document.body).appendChild(el);
  return el;
}
