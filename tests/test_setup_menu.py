"""Меню «Настроить» внутри панели: чистая логика setup_ws.py и проводка.

Владелец поправлял масштаб одного датчика через мастер Home Assistant, проходя
формы всех сущностей устройства. Здесь - правила, на которых держится правка
одной сущности напрямую: ничего чужого не стереть, адрес хаба сменить вместе с
детьми, ключ наружу не отдать. На настоящем ядре то же проверяет канарейка
(tools/canary_probe).
"""

import ast
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "custom_components", "bms_integration")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


SOURCE = read("setup_ws.py")
TREE = ast.parse(SOURCE)
PURE = {"dp_of", "dp_options", "find_entity", "schema_keys", "schema_defaults", "without_new_defaults",
        "merged_entity", "changed_fields", "readable_invalid", "children_on_host"}


def _load():
    # vol нужен только аннотациям - сами функции от Home Assistant не зависят.
    vol = type("vol", (), {"Schema": object})
    names = {"Any": object, "vol": vol, "CONF_ID": "id", "CONF_PLATFORM": "platform", "CONF_DPS_STRINGS": "dps_strings",
             "CONF_ENTITIES": "entities", "CONF_DEVICES": "devices", "CONF_HOST": "host", "CONF_GATEWAY_ID": "gateway_id"}
    body = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name in PURE]
    exec(compile(ast.Module(body=body, type_ignores=[]), "setup_ws.py", "exec"), names)
    return names


NS = _load()


class Datapoints(unittest.TestCase):
    def test_stored_live_and_referenced_are_offered_in_order(self):
        config = {
            "dps_strings": ["10 ( code: temp , value: 5 )", "2 ( value: 7 )"],
            "entities": [{"id": "33", "platform": "climate", "current_temperature_dp": "101", "min_temperature": 5}],
        }
        lines = NS["dp_options"](config, {"2": 9, "104": 1})
        self.assertEqual([NS["dp_of"](x) for x in lines], ["2", "10", "33", "101", "104"])
        self.assertEqual(lines[0], "2 ( value: 7 )")

    def test_device_without_any_datapoints(self):
        self.assertEqual(NS["dp_options"]({}, {}), [])


class OneEntityAtATime(unittest.TestCase):
    CONFIG = {"entities": [{"id": 1, "platform": "light"}, {"id": "1", "platform": "sensor"}]}

    def test_same_datapoint_on_two_platforms(self):
        self.assertEqual(NS["find_entity"](self.CONFIG, "sensor", "1")["platform"], "sensor")
        self.assertEqual(NS["find_entity"](self.CONFIG, "light", "1")["platform"], "light")
        self.assertIsNone(NS["find_entity"](self.CONFIG, "switch", "1"))

    def test_what_the_form_does_not_show_survives(self):
        old = {"id": "1", "platform": "light", "color_calibration": {"m": 1}, "color_points": [1],
               "icon": "mdi:x", "brightness": "2", "scene": "5"}
        new = NS["merged_entity"](old, {"brightness": "3"}, {"brightness", "scene", "friendly_name"})
        self.assertEqual(new["color_calibration"], {"m": 1})
        self.assertEqual(new["color_points"], [1])
        self.assertEqual(new["icon"], "mdi:x")
        self.assertEqual(new["brightness"], "3")
        # Очищенное в форме поле должно исчезнуть, а не вернуться прежним.
        self.assertNotIn("scene", new)

    def test_defaults_do_not_count_as_an_edit(self):
        old = {"id": "24", "platform": "sensor", "scaling": 0.01}
        clean = {"scaling": 0.1, "entity_category": "None", "friendly_name": ""}
        kept = NS["without_new_defaults"](old, clean, {"entity_category": "None", "friendly_name": ""})
        self.assertEqual(kept, {"scaling": 0.1})
        self.assertEqual(NS["changed_fields"](old, {**old, **kept}), {"scaling"})
        # Сменённое на другое умолчание - это правка.
        kept = NS["without_new_defaults"]({"entity_category": "config"}, clean, {"entity_category": "None"})
        self.assertEqual(kept["entity_category"], "None")


class HubAddress(unittest.TestCase):
    def test_only_children_on_the_same_address_follow_the_hub(self):
        entry = type("Entry", (), {"data": {"devices": {
            "hub": {"host": "10.0.0.5"},
            "a": {"host": "10.0.0.5", "gateway_id": "hub"},
            "b": {"host": "10.0.0.9", "gateway_id": "hub"},
            "c": {"host": "10.0.0.5", "gateway_id": "other"},
        }}})
        self.assertEqual(NS["children_on_host"](entry, "hub"), ["a"])
        self.assertEqual(NS["children_on_host"](entry, "a"), [])


class ReadableErrors(unittest.TestCase):
    def test_field_and_reason_in_russian(self):
        item = type("Err", (Exception,), {"path": ["scaling"], "msg": "expected float"})()
        err = type("Many", (Exception,), {"errors": [item]})()
        self.assertEqual(NS["readable_invalid"](err, {"scaling": "Множитель"}), "Множитель: нужно число")


class Wiring(unittest.TestCase):
    def functions(self):
        return {n.name: n for n in ast.walk(TREE) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def test_every_command_is_admin_only_and_registered(self):
        listing = next(n for n in TREE.body if isinstance(n, ast.AnnAssign) and n.target.id == "COMMANDS")
        commands = [e.id for e in listing.value.elts]
        functions = self.functions()
        self.assertEqual(set(commands), {n for n in functions if n.startswith("ws_")})
        for name in commands:
            order = [ast.unparse(d).split("(")[0] for d in functions[name].decorator_list]
            self.assertEqual(order, ["websocket_api.websocket_command", "websocket_api.require_admin",
                                     "websocket_api.async_response", "_answers"], name)
        self.assertIn("*setup_ws.COMMANDS", read("websocket.py"))

    def test_changes_are_audited(self):
        for name in ("ws_entity_save", "ws_entity_remove", "ws_device_save", "ws_export_template"):
            body = ast.unparse(self.functions()[name])
            self.assertIn("_LOGGER.warning", body, name)
            self.assertIn("_who(connection)", body, name)

    def test_the_key_never_reaches_the_browser(self):
        fields = re.search(r"DEVICE_FIELDS = \((.*?)\)", SOURCE, re.S).group(1)
        self.assertNotIn("CONF_LOCAL_KEY", fields)
        body = ast.unparse(self.functions()["ws_device_form"])
        self.assertIn("'has_key': bool(", body)
        self.assertNotIn("'local_key'", body)

    def test_module_is_served_with_the_panel(self):
        # Файл не в списке panel.py - браузер держал бы вчерашнюю копию.
        self.assertIn('"setup_menu.js"', read("panel.py"))

    def test_nothing_sends_people_back_to_home_assistant_settings(self):
        self.assertNotIn("/config/integrations/integration/", read("panel", "panel.js"))


class WizardAnswers(unittest.TestCase):
    FLOW = read("config_flow.py")

    def test_empty_account_is_refused_before_the_request(self):
        body = self.FLOW[self.FLOW.index("async def attempt_cloud_connection"):]
        self.assertLess(body.index("cloud_fields_required"), body.index("TuyaCloudApi("))
        for name in ("strings.json", "translations/ru.json", "translations/en.json"):
            self.assertEqual(read(*name.split("/")).count('"cloud_fields_required"'), 2, name)

    def test_silent_address_is_not_an_unknown_error(self):
        body = self.FLOW[self.FLOW.index("async def async_step_configure_device"):]
        self.assertIn('except OSError as ex:', body)
        after = body[body.index("except OSError as ex:"):]
        self.assertIn('errors["base"] = "cannot_connect"', after[: after.index("except (ValueError")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
