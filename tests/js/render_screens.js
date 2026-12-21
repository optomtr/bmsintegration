/**
 * Отрисовка каждого экрана панели с подставными данными.
 *
 * Панель нельзя открыть без входа в Home Assistant, а `node --check` ловит
 * только синтаксис. Здесь класс инстанцируется по-настоящему и у него
 * вызывается каждый экран: опечатка в шаблоне, обращение к полю, которого
 * бэкенд не присылает, или неверная форма данных дают исключение здесь, а не
 * у оператора на объекте.
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = path.join(__dirname, "..", "..", "custom_components",
                         "bms_integration", "panel", "panel.js");

// --- минимальный DOM ------------------------------------------------------
class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.dataset = {};
    this.style = {};
    this.children = [];
    this.innerHTML = "";
    this.textContent = "";
    this.scrollTop = 0;
    this.parentElement = null;
  }
  appendChild(c) { this.children.push(c); c.parentElement = this; return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  remove() {}
  addEventListener() {}
  removeEventListener() {}
  querySelector() { return null; }
  getElementById() { return null; }
  attachShadow() { return this; }
  focus() {}
  click() {}
}

class FakeHTMLElement extends FakeElement {}

const registry = {};
const sandbox = {
  HTMLElement: FakeHTMLElement,
  // Повторяем настоящий реестр: у него есть и get - панель на него опирается,
  // чтобы не регистрировать имя дважды.
  customElements: {
    define: (name, cls) => (registry[name] = cls),
    get: (name) => registry[name],
  },
  document: {
    createElement: (tag) => new FakeElement(tag),
    body: new FakeElement("body"),
    addEventListener() {}, removeEventListener() {},
    visibilityState: "visible",
  },
  window: { history: { pushState() {} }, dispatchEvent() {} },
  setInterval: () => 0, clearInterval: () => {},
  setTimeout: (fn) => 0, clearTimeout: () => {},
  Date, Math, JSON, Set, Map, Intl, URL: { createObjectURL: () => "blob:x", revokeObjectURL() {} },
  Blob: function () {}, console,
  navigator: { clipboard: { writeText: async () => {} } },
  CustomEvent: function () {},
  confirm: () => true, prompt: () => "1", alert: () => {},
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(SOURCE, "utf8"), sandbox, { filename: "panel.js" });

// --- подставные данные, повторяющие форму ответов бэкенда -----------------
const device = (id, name, extra = {}) => ({
  entry_id: "e1", device_id: id, name, host: "10.0.0.7", protocol: "3.5",
  model: "", node_id: null, gateway_id: null, is_subdevice: false,
  is_gateway: false, sub_device_count: 0, state: "online", connected: true,
  available: true, retries: 0, last_error: "", config_issue: "",
  enable_debug: false, last_update_age: 3.2, quiet: false,
  registry_id: "r1", area_id: "a1", area_name: "Гостиная",
  entity_count: 2, entities: [], dps_count: 2, ...extra,
});

const fixtures = {
  overview: {
    devices: [device("d1", "Реле"), device("d2", "Шлюз", { is_gateway: true, sub_device_count: 3 })],
    // Форма должна повторять _summary() из websocket.py: пропущенное поле
    // здесь означает "undefined" на плитке у оператора.
    summary: { total: 2, online: 2, connecting: 0, reconnecting: 0, grace: 0,
               unavailable: 0, hub_offline: 0, ignoring: 0, config: 0, bad_gateways: 0, bad_gateway_children: 0,
               gateways: 1, subdevices: 0, quiet: 0, entities: 4 },
    entries: [{ entry_id: "e1", title: "Дом", devices: 2, entities: 4, problems: 0, no_cloud: true }],
  },
  topology: { tree: [{ id: "n1", kind: "entry", name: "Дом", state: "online", children: [
    { id: "n2", kind: "device", name: "Реле", state: "online", device_id: "d1", children: [] }] }] },
  device: { device: device("d1", "Реле", { entities: [
      { entity_id: "switch.rele", name: "Реле", domain: "switch", dp_id: "1", state: "on", disabled: false }] }),
    gateway: null, children: [], config: { host: "10.0.0.7", entities: [], dps_strings: ["1 (value: True)"] },
    entity_configs: [{ id: "1", platform: "switch", name: "Реле", device_class: "", mapping: { id: "1", platform: "switch" } }],
    dps: [{ id: "1", value: true, name: "Реле", entity: "switch.rele" }],
    events: [], values: { "1": true }, diagnostics: { history: [] } },
  logs: { entries: [{ time: Date.now() / 1000, level: "INFO", logger: "x", message: "привет" }] },
  report: { entries: [{ ts: new Date().toISOString(), event: "disconnect_detected", name: "Реле",
                        device_id: "d1", reason: "socket closed" }] },
  discovered: { devices: [
    { device_id: "new1", host: "10.0.0.9", protocol: "3.5",
      product_key: "", configured: false, serves: 0, is_known_gateway: false },
    // Шлюз, за которым уже настроены узлы: не «новое устройство».
    { device_id: "gw1", host: "10.0.0.5", protocol: "3.5", product_key: "",
      configured: false, serves: 26, is_known_gateway: true,
      serves_example: "1 этаж кухня" },
  ], listening: true },
  areas: { areas: [{ area_id: "a1", name: "Гостиная", icon: null,
                     devices: [{ device_id: "d1", name: "Реле", state: "online",
                                 entity_count: 2, registry_id: "r1", is_gateway: false }] }],
           unassigned: [{ device_id: "d2", name: "Шлюз", state: "online", entity_count: 0,
                          registry_id: null, is_gateway: true }],
           total_devices: 2 },
  settings: { entries: [{ entry_id: "e1", title: "Дом", home_name: "", grace_period: 120,
                          startup_grace: 300, watchdog_interval: 30, debug: false }],
              defaults: { grace_period: 120, startup_grace: 300, watchdog_interval: 30 } },
  replace: {
    targets: [{ entry_id: "e1", device_id: "d1", name: "Реле", host: "10.0.0.7",
                protocol: "3.5", model: "", node_id: null, gateway_id: null,
                is_subdevice: false, area_name: "Гостиная", registry_id: "r1",
                entities: [{ entity_id: "switch.rele", name: "Реле", domain: "switch",
                             state: "on", area_id: "a1" }],
                entity_count: 1, datapoints: ["1"], children: [] }],
    candidates: [{ device_id: "new1", host: "10.0.0.9", protocol: "3.5",
                   product_key: "", configured: false }],
    credentials_suspects: ["d1"],
  },
};

const Panel = registry["bms-devices-panel"];
if (!Panel) { console.error("панель не зарегистрировала свой веб-компонент"); process.exit(1); }

const screens = ["overview", "map", "device", "add", "rooms", "events", "settings"];
let failed = 0;
for (const screen of screens) {
  const panel = new Panel();
  panel.d = JSON.parse(JSON.stringify(fixtures));
  panel.s.screen = screen;
  panel.s.deviceId = "d1";
  if (screen === "add") {
    panel.s.replaceTarget = "d1";   // карточка замены раскрыта
    panel.s.addDevice = "new1";     // и форма добавления тоже
  }
  const view = {
    overview: () => panel.vOverview(), map: () => panel.vMap(), device: () => panel.vDevice(),
    add: () => panel.vAdd(), rooms: () => panel.vRooms(), events: () => panel.vEvents(),
    settings: () => panel.vSettings(),
  }[screen];
  try {
    const html = view();
    if (typeof html !== "string" || html.length < 40) {
      console.error(`  ✗ ${screen}: пустой результат`); failed++; continue;
    }
    const at = html.indexOf("undefined");
    if (at >= 0) {
      console.error(`  ✗ ${screen}: undefined в разметке -> ...${
        html.slice(Math.max(0, at - 120), at + 40).replace(/\s+/g, " ")}...`);
      failed++; continue;
    }
    console.log(`  ✓ ${screen} (${html.length} символов)`);
  } catch (err) {
    console.error(`  ✗ ${screen}: ${err && err.stack ? err.stack.split("\n").slice(0, 3).join(" | ") : err}`);
    failed++;
  }
}

// Устройство с пустыми данными: панель не должна падать до первого ответа.
try {
  const empty = new Panel();
  empty.d = { overview: null, topology: null, device: null, logs: null, report: null,
              discovered: null, areas: null, settings: null, replace: null };
  for (const s of screens) { empty.s.screen = s; empty.paint(); }
  console.log("  ✓ экраны переживают отсутствие данных");
} catch (err) {
  console.error(`  ✗ пустые данные: ${err}`); failed++;
}

// Экран «Добавить» обязан отделять шлюз от нового устройства и объяснять,
// почему узлов за шлюзом в списке нет: без этого установщик считает панель
// сломанной, а на шлюзе жмёт «Добавить».
try {
  // Тесты выше зовут отрисовку экрана напрямую - без построения DOM,
  // так что и здесь берём разметку из самого представления.
  const p2 = new Panel();
  p2.d = JSON.parse(JSON.stringify(fixtures));
  p2.s.screen = "add";
  p2.s.addDevice = null;
  const html = p2.vAdd();
  const cases = [
    ["шлюз не попал в «Найденные устройства»", /Найденные устройства · 1/.test(html)],
    ["шлюз показан отдельным блоком", html.includes("уже обслуживающие устройства")],
    ["сказано, сколько за ним настроено", html.includes("26")],
    ["объяснено, что узлы за шлюзом не вещают",
     html.includes("не вещают") || html.includes("не появятся")],
    ["на шлюзе нет кнопки «Добавить»", !html.includes('data-id="gw1"')],
  ];
  // Объект после перепривязки: лежит весь - кнопка обновления ключей обязана
  // предлагаться сама, без хождения по настройкам.
  const p3 = new Panel();
  p3.d = JSON.parse(JSON.stringify(fixtures));
  p3.d.overview.devices.forEach((d) => { d.state = "unavailable"; d.connected = false; });
  p3.d.overview.entries[0].no_cloud = false;   // ключи есть откуда взять
  p3.s.screen = "overview";
  const over = p3.vOverview();
  cases.push(["когда лежит весь объект — предложено обновить ключи",
              over.includes("Обновить ключи из облака")]);
  // Без облака брать ключи неоткуда - кнопку показывать нечестно.
  const p4 = new Panel();
  p4.d = JSON.parse(JSON.stringify(fixtures));
  p4.d.overview.devices.forEach((d) => { d.state = "unavailable"; d.connected = false; });
  p4.s.screen = "overview";
  cases.push(["без облака кнопка не предлагается",
              !p4.vOverview().includes("Обновить ключи из облака")]);
  // Переключатель «Устройства / Сущности» на обзоре. Одно устройство на
  // связи с двумя сущностями, второе лежит, и у него пять.
  const tileValue = (html, label) => {
    const m = html.match(new RegExp(label + "</span></div>\\s*<div class=\"tv\"><span[^>]*>(\\d+)</span>"));
    return m ? Number(m[1]) : null;
  };
  const mixed = () => {
    const p = new Panel();
    p.d = JSON.parse(JSON.stringify(fixtures));
    p.d.overview.devices[0].entity_count = 2;
    p.d.overview.devices[1].entity_count = 5;
    p.d.overview.devices[1].state = "unavailable";
    p.s.screen = "overview";
    p.s.entryFilter = "e1";          // считать по строкам, а не по сводке сервера
    return p;
  };
  const pd = mixed();
  pd.s.countBy = "devices";
  const byDev = pd.vOverview();
  const pe = mixed();
  pe.s.countBy = "entities";
  const byEnt = pe.vOverview();
  cases.push(["по устройствам: всего 2", tileValue(byDev, "Всего устройств") === 2]);
  cases.push(["по сущностям: всего 7", tileValue(byEnt, "Всего сущностей") === 7]);
  cases.push(["по сущностям: онлайн 2", tileValue(byEnt, "Онлайн") === 2]);
  cases.push(["по сущностям: недоступно 5", tileValue(byEnt, "Недоступно") === 5]);
  cases.push(["переключатель показывает выбранное",
              /data-by="entities" aria-pressed="true"/.test(byEnt)
              && /data-by="devices" aria-pressed="true"/.test(byDev)]);
  cases.push(["в режиме сущностей нет undefined", !byEnt.includes("undefined")]);
  // Список «требуют внимания» - это устройства: текст «все N на связи»
  // не должен подхватывать число сущностей.
  const calm = new Panel();
  calm.d = JSON.parse(JSON.stringify(fixtures));
  calm.s.countBy = "entities";
  cases.push(["«все на связи» считает устройства, а не сущности",
              calm.vOverview().includes("Все 2 устройств на связи")]);

  // Очистка ленты инцидентов на обзоре: скрывает бывшее, не новое, и не
  // трогает журнал в разделе «События».
  const withFeed = () => {
    const p = new Panel();
    p.d = JSON.parse(JSON.stringify(fixtures));
    p.d.report.entries = [
      { ts: "2026-09-23T10:00:00+00:00", event: "disconnect_detected", name: "Старый сбой", device_id: "d1", reason: "" },
      { ts: "2026-09-23T12:00:00+00:00", event: "disconnect_detected", name: "Новый сбой", device_id: "d1", reason: "" },
    ];
    return p;
  };
  const f0 = withFeed().vOverview();
  cases.push(["до очистки видны оба инцидента и кнопка «Очистить»",
              f0.includes("Старый сбой") && f0.includes("Новый сбой") && f0.includes('data-act="feed-clear"')]);
  const fc = withFeed();
  fc.s.feedClearedAt = Date.parse("2026-09-23T11:00:00+00:00");
  const f1 = fc.vOverview();
  cases.push(["после очистки старое скрыто", !f1.includes("Старый сбой")]);
  cases.push(["инцидент после очистки виден", f1.includes("Новый сбой")]);
  cases.push(["после очистки есть «Вернуть»", f1.includes('data-act="feed-restore"')]);
  cases.push(["раздел «События» очистку не видит",
              (() => { fc.s.screen = "events"; const ev = fc.vEvents(); return ev.includes("Старый сбой"); })()]);
  const fe = new Panel();
  fe.d = JSON.parse(JSON.stringify(fixtures));
  fe.d.report.entries = [];
  cases.push(["пустую ленту нечего очищать", !fe.vOverview().includes('data-act="feed-clear"')]);

  // Графики обзора: кольцо, состав, комнаты.
  const pg = new Panel();
  pg.d = JSON.parse(JSON.stringify(fixtures));
  pg.d.overview.devices = [
    device("g", "Шлюз", { is_gateway: true, sub_device_count: 2, entity_count: 2, area_name: null }),
    device("z1", "Лампа", { is_subdevice: true, gateway_id: "g", entity_count: 3, area_name: "Кухня" }),
    device("z2", "Реле", { is_subdevice: true, gateway_id: "g", entity_count: 2, area_name: "Кухня", state: "unavailable" }),
    device("w", "Розетка", { entity_count: 4, area_name: "Холл" }),
  ];
  pg.s.entryFilter = "e1";
  const g1 = pg.vOverview();
  // Число в строке легенды или полосы: от подписи до ближайшего data-count.
  const legendN = (html, label) => {
    const part = html.split('<span class="bl">' + label + "</span>")[1];
    const m = part && part.split('<span class="bl">')[0].match(/data-count="(\d+)"/);
    return m ? Number(m[1]) : null;
  };
  cases.push(["кольцо: 3 из 4 онлайн = 75%", /data-count="75">75<\/span>%/.test(g1)]);
  cases.push(["состав: Wi-Fi 1, Zigbee 2, шлюзы 1",
              legendN(g1, "Wi-Fi напрямую") === 1 && legendN(g1, "Zigbee за шлюзом") === 2 && legendN(g1, "Шлюзы") === 1]);
  cases.push(["комнаты: Кухня 2, Без комнаты 1", legendN(g1, "Кухня") === 2 && legendN(g1, "Без комнаты") === 1]);
  pg.s.countBy = "entities";
  const g2 = pg.vOverview();
  cases.push(["по сущностям кольцо: 9 из 11 = 82%", /data-count="82">82<\/span>%/.test(g2)]);
  cases.push(["по сущностям Zigbee 5, шлюзы 2, Кухня 5, Без комнаты 2",
              legendN(g2, "Zigbee за шлюзом") === 5 && legendN(g2, "Шлюзы") === 2 &&
              legendN(g2, "Кухня") === 5 && legendN(g2, "Без комнаты") === 2]);

  // Честный статус: «сокет открыт» и «работает» - разные вещи.
  const ph = new Panel();
  ph.d = JSON.parse(JSON.stringify(fixtures));
  ph.d.overview.devices = [
    device("a", "Лампа", { is_subdevice: true, state: "hub_offline", last_error: "Шлюз «X5» на связи, но не видит это устройство" }),
    device("b", "Кондиционер", { is_subdevice: true, state: "ignoring", last_error: "команды не выполнило" }),
    device("c", "Реле"), device("e", "Реле 2"),
  ];
  ph.s.entryFilter = "e1";
  const h1 = ph.vOverview();
  cases.push(["неслушающееся и невидимое шлюзу - не «онлайн»", /data-count="50">50<\/span>%/.test(h1)]);
  cases.push(["названы оба новых состояния", h1.includes("Не слушается") && h1.includes("Шлюз не видит")]);
  cases.push(["в списке внимания видна причина",
              h1.includes("на связи, но не видит это устройство") && h1.includes("команды не выполнило")]);
  ph.d.topology.tree[0].children = [{ id: "a", kind: "device", name: "Лампа", state: "hub_offline", device_id: "a", children: [] }];
  ph.s.selected = "a";
  const h2 = ph.vMap();
  cases.push(["карточка узла объясняет состояние", /warnbox[\s\S]*Шлюз «X5» на связи/.test(h2)]);

  // Вступление - один раз на заход в обзор. Экран перерисовывается при
  // каждом опросе; без этой проверки кольцо и числа проигрывались бы заново
  // каждые несколько секунд.
  const pi = new Panel();
  pi.d = JSON.parse(JSON.stringify(fixtures));
  const els = {};
  pi.shadowRoot = { getElementById: (id) => (els[id] ||= sandbox.document.createElement("div")),
                    querySelector: () => null, querySelectorAll: () => [], activeElement: null };
  pi._built = true;
  const introNow = () => /class="pad col16 intro"/.test(els.main.innerHTML);
  pi.s.screen = "overview";
  pi.paint();
  const first = introNow();
  pi.paint(true);
  const onPoll = introNow();
  pi.s.screen = "events"; pi.paint(); pi.s.screen = "overview"; pi.paint();
  const back = introNow();
  pi.paint(true);
  pi.onClick({ composedPath: () => [{ dataset: { act: "count-by", by: "entities" } }] });
  const onToggle = introNow();
  cases.push(["вступление на первом показе обзора", first]);
  cases.push(["опрос вступление не повторяет", !onPoll]);
  cases.push(["возврат на обзор играет его снова", back]);
  cases.push(["переключение режима играет его снова", onToggle]);

  // Меню «Настроить» живёт в панели: кнопки есть, и наружу никто не уводит.
  const ps = new Panel();
  ps.d = JSON.parse(JSON.stringify(fixtures));
  ps.s.deviceId = "d1"; ps.s.deviceTab = "entities";
  ps.d.device.entity_configs.push({ id: "9", platform: "sensor", name: "Потерянный", mapping: {} });
  const ents = ps.vDevice(), sets = ps.vSettings();
  cases.push(["сущность правится по платформе и датапоинту", ents.includes('data-platform="switch" data-dp="1"')]);
  cases.push(["сущность без записи в HA тоже можно открыть", ents.includes("Потерянный") && ents.includes('data-platform="sensor" data-dp="9"')]);
  cases.push(["у устройства есть «Изменить» и «Добавить сущность»", ents.includes('data-act="setup-device"') && ents.includes("Добавить сущность")]);
  cases.push(["в настройках всё меню мастера", ["add_device", "configure_cloud", "add_cloud_lock"].every((x) => sets.includes(`data-step="${x}"`)) && sets.includes('data-act="setup-pick"')]);

  for (const [name, ok] of cases) {
    if (ok) console.log(`  ✓ ${name}`);
    else { console.error(`  ✗ ${name}`); failed++; }
  }
} catch (err) {
  console.error(`  ✗ экран «Добавить»: ${err}`); failed++;
}

process.exit(failed ? 1 : 0);
