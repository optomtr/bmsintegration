/**
 * Окно настройки панели (panel/setup_menu.js): чистые функции.
 *
 * Здесь живут ошибки вида «сохранил датчик, а число стало текстом» или
 * «true превратилось в строку, и термостат перестал понимать режим».
 *
 *   node tests/test_setup_menu_js.mjs
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const code = readFileSync(join(HERE, "..", "custom_components", "bms_integration", "panel", "setup_menu.js"));
const m = await import(`data:text/javascript;base64,${code.toString("base64")}`);

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; console.log(`  ✓ ${name}`); }
  catch (err) { failed++; console.error(`  ✗ ${name}: ${err?.message || err}`); }
}
function eq(a, b) {
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`ожидалось ${JSON.stringify(b)}, получено ${JSON.stringify(a)}`);
}

const scaling = { name: "scaling", type: "float", optional: true, valueMin: -1000000, valueMax: 1000000 };
const dp = { name: "id", required: true, selector: { select: { options: [{ value: "24", label: "24 ( code: temp , value: 11 )" }] } } };
const modes = { name: "hvac_mode_set", optional: true, selector: { object: {} } };

test("случай владельца: 1,1 вместо 11 - верное показание есть среди вариантов", () => {
  const list = m.scaleChoices(11, 0, 0.1);
  eq(list.find((x) => x.on).reading, 1.1);
  eq(list.find((x) => x.reading === 11).factor, 1);
});
test("свой множитель тоже среди вариантов, поправка учтена", () => {
  const list = m.scaleChoices(200, -2, 0.05);
  eq(list.find((x) => x.on), { factor: 0.05, on: true, reading: 8 });
});
test("нечисловое или нулевое показание не предлагаем угадывать", () => {
  eq(m.scaleChoices("hot", 0, 1), []); eq(m.scaleChoices(0, 0, 1), []); eq(m.scaleChoices(undefined, 0, 1), []);
});
test("датапоинт подписан живым значением, пустой код не показан", () => {
  eq(m.dpLabel("24 ( code: temp , value: 5 )", { 24: 11 }), "24 · temp · сейчас 11");
  eq(m.dpLabel("24 ( code: dp_24 , value: 5 )", {}), "24");
  eq(m.isDpField(dp), true); eq(m.isDpField(scaling), false);
});
test("число с запятой - число, мусор - ошибка поля, пустое не отправляется", () => {
  eq(m.collect([scaling], { scaling: "0,1" }), { payload: { scaling: 0.1 }, errors: {} });
  eq(m.collect([scaling], { scaling: "abc" }), { payload: {}, errors: { scaling: "Нужно число" } });
  eq(m.collect([scaling], { scaling: "" }), { payload: {}, errors: {} });
  eq(m.collect([{ name: "x", type: "integer", valueMin: 10, valueMax: 100 }], { x: "5" }).errors, { x: "Не меньше 10" });
  eq(m.collect([dp], { id: "" }).errors, { id: "Заполните поле" });
});
test("очищенное имя уходит пустым, а не остаётся прежним", () => {
  eq(m.collect([{ name: "friendly_name", type: "string" }], { friendly_name: "" }).payload, { friendly_name: "" });
});
test("словарь туда и обратно не меняет типов", () => {
  for (const v of [{ heat: true, off: false }, { a: "true", b: 1, c: "1", d: "07", e: "вкл" }, {}, ["x", "2", 3]]) {
    eq(m.collect([modes], { hvac_mode_set: m.mapToRows(v) }).payload.hvac_mode_set, v);
  }
});
test("порядок и типы строк словаря при правке", () => {
  eq(m.rowsToMap([{ key: " heat ", value: "true" }, { key: "", value: "x" }, { key: "n", value: "12" }]), { heat: true, n: 12 });
});
test("начальные значения: своё, подсказка мастера, умолчание", () => {
  eq(m.initialValue(scaling, { scaling: 0.1 }), "0.1");
  eq(m.initialValue({ name: "host", type: "string", description: { suggested_value: "10.0.0.5" } }), "10.0.0.5");
  eq(m.initialValue({ name: "p", type: "string", default: "auto" }), "auto");
  eq(m.initialValue({ name: "b", type: "boolean", default: true }, { b: false }), false);
});
test("редкие поля спрятаны, заполненные - на виду", () => {
  const fields = ["friendly_name", "eco_value", "preset_value", "eco_x"].map((name) => ({ name, type: "string" }));
  const { top, more } = m.splitFields(fields, { eco_value: "1" });
  eq(top.map((f) => f.name), ["friendly_name", "eco_value"]); eq(more.length, 2);
});
test("подписи и подстановки без разметки", () => {
  eq(m.cleanLabel("(Необязательно) DP режима *position*"), "DP режима position");
  eq(m.fill("Ошибка: {err_msg}. `x` {нет}", { err_msg: "связь" }), "Ошибка: связь. x {нет}");
  eq(m.errorText({ status_code: 400, body: { errors: { host: "нужен адрес" } } }), "нужен адрес");
});
test("частое - сверху, неизвестная платформа не теряется", () => {
  const order = m.platformOrder(["vacuum", "sensor", "новая", "switch"]);
  eq(order, ["switch", "sensor", "vacuum", "новая"]);
});

console.log(`\n${passed} пройдено, ${failed} упало`);
process.exit(failed ? 1 : 0);
