"""Headless answers must agree with what the JADX-GUI plugin says for the same question."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.server import headless, javasource
from src.server.tools import resource_tools

WIDGET = r'''package com.app;

import x.Y;

/* renamed from: Old */
@kotlin.Metadata(d1 = {"a{b", "c;d"}, k = 1)
public class Widget<T> extends android.view.View {
    public static final int[] SIZES = {1, 2};
    private java.lang.String listenerTag = "}{ setLogo(";
    // handle a renamedThing here
    java.util.Map<java.lang.String, java.lang.Integer> cache;

    static {
        java.lang.System.loadLibrary("w");
    }

    public Widget(int i) {
    }

    @java.lang.Override // android.view.View
    /*
        Code decompiled incorrectly, please refer to instructions dump.
    */
    public void setLogo(android.graphics.drawable.Drawable drawable) {
        this.cache = null;
    }

    public void setLogo(int i) {
        if (i > 0) {
            setLogo(com.app.Res.load(i));
        }
    }

    public <V extends T> V pick(java.util.List<? extends V> list, long[] jArr, java.lang.String... strArr) {
        return null;
    }

    void a() {
        int one = 1;
    }

    void A() {
        int two = 2;
    }

    public static void helper(int i) {
    }

    private void hidden() {
    }

    public interface OnTap {
        void onTapped(int i);
    }

    public enum Mode {
        FAST("f") { int x() { return 1; } },
        SLOW("s");

        final java.lang.String code;

        Mode(java.lang.String str) {
            this.code = str;
        }
    }
}
'''

CALLER = '''package com.app;

public final class Caller {
    com.app.Widget widget = new com.app.Widget(1);

    public void onCreateView() {
        this.widget.setLogo(3);
        com.app.Widget.helper(2);
        hidden();
        java.lang.Object o = this.widget.cache;
        // widget.setLogo(4)
        java.lang.String s = ".setLogo(5)";
        com.app.Widget.Mode mode = com.app.Widget.Mode.FAST;
    }
}
'''

OTHER = '''package com.other;

public final class Other {
    int cache;

    void run() {
        this.q.setLogo(1, 2);
        this.q.setLogo(6);
        helper(1);
        cache = 3;
        this.q.a();
    }
}
'''


class ParityBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, text in {"com/app/Widget": WIDGET, "com/app/Caller": CALLER,
                           "com/other/Other": OTHER,
                           "defpackage/a5": "package defpackage;\n\npublic class a5 {\n}\n"}.items():
            path = self.root / "sources" / f"{name}.java"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        for target, value in (("_cache_dir", lambda: self.root),
                              ("_decompile_locked", lambda: {}), ("_runtime", {"apk": None})):
            p = patch.object(headless, target, value)
            p.start()
            self.addCleanup(p.stop)

    def ask(self, endpoint, **params):
        return headless._handle_sync(endpoint, params, post=False)

    def method(self, name, signature=None, cls="com.app.Widget"):
        return self.ask("method-by-name", class_name=cls, method_name=name,
                        **({"method_signature": signature} if signature else {}))

    def search(self, term, scope, **more):
        result = self.ask("search-classes-by-keyword", search_term=term, search_in=scope, **more)
        self.assertNotIn("error", result)
        return [c["class_name"] for c in result["classes"]]

    def refs(self, kind, **params):
        result = self.ask(f"xrefs-to-{kind}", **{"class_name": "com.app.Widget", **params})
        self.assertNotIn("error", result)
        return result["references"]


class ClassTests(ParityBase):
    def test_nested_classes_are_listed(self):
        self.assertEqual(self.ask("all-classes")["classes"], [
            "com.app.Caller", "com.app.Widget", "com.app.Widget.Mode",
            "com.app.Widget.OnTap", "com.other.Other", "defpackage.a5"])
        self.assertEqual(self.ask("package-tree")["total_classes"], 6)

    def test_nested_class_by_either_spelling(self):
        for name in ("com.app.Widget.Mode", "com.app.Widget$Mode"):
            with self.subTest(name=name):
                result = self.ask("class-source", class_name=name)
                self.assertEqual(result["class_name"], "com.app.Widget.Mode")
                self.assertTrue(result["response"].startswith("    public enum Mode {"))
                self.assertNotIn("OnTap", result["response"])

    def test_missing_nested_class_names_the_outer_one(self):
        self.assertIn("'com.app.Widget' exists",
                      self.ask("class-source", class_name="com.app.Widget$1")["error"])

    def test_default_package_class_without_prefix(self):
        self.assertEqual(self.ask("class-source", class_name="a5")["class_name"], "defpackage.a5")

    def test_members_belong_to_their_own_class(self):
        names = [m["name"] for m in self.ask("methods-of-class", class_name="com.app.Widget")["methods"]]
        self.assertEqual(names, ["Widget", "setLogo", "setLogo", "pick", "a", "A", "helper", "hidden"])
        tap = self.ask("methods-of-class", class_name="com.app.Widget.OnTap")
        self.assertEqual([m["name"] for m in tap["methods"]], ["onTapped"])
        fields = [f["name"] for f in self.ask("fields-of-class", class_name="com.app.Widget")["fields"]]
        self.assertEqual(fields, ["SIZES", "listenerTag", "cache"])
        fields = [f["name"] for f in self.ask("fields-of-class", class_name="com.app.Widget.Mode")["fields"]]
        self.assertEqual(fields, ["FAST", "SLOW", "code"])


class OverloadTests(ParityBase):
    def test_signature_selects_the_overload(self):
        cases = {"(I)V": "setLogo(int i)", "(int)": "setLogo(int i)", "setLogo(I)V": "setLogo(int i)",
                 "(Landroid/graphics/drawable/Drawable;)V": "Drawable drawable",
                 "(Drawable drawable)": "Drawable drawable"}
        for signature, expected in cases.items():
            with self.subTest(signature=signature):
                result = self.method("setLogo", signature)
                self.assertIn(expected, result["decl"])
                self.assertNotIn("overloads", result)
        self.assertIn("int i", self.method("setLogo(I)V")["decl"])
        self.assertTrue(self.method("setLogo", "(I)V")["code"].rstrip().endswith("}"))

    def test_no_matching_overload_is_an_error_that_lists_them(self):
        for signature in ("(J)V", "()V", "([I)V", "(I)Z"):
            with self.subTest(signature=signature):
                result = self.method("setLogo", signature)
                self.assertIn("no overload", result["error"])
                self.assertEqual(len(result["overloads"]), 2)

    def test_ambiguous_name_says_so(self):
        self.assertEqual(len(self.method("setLogo")["overloads"]), 2)

    def test_generic_array_and_vararg_parameters(self):
        for signature in ("(Ljava/util/List;[J[Ljava/lang/String;)Ljava/lang/Object;",
                          "(java.util.List<Foo>, long[], String...)"):
            self.assertIn("pick", self.method("pick", signature)["decl"])

    def test_case_and_constructors(self):
        self.assertIn("one", self.method("a")["code"])
        self.assertIn("two", self.method("A")["code"])
        for name in ("Widget", "<init>"):
            self.assertIn("Widget(int i)", self.method(name)["decl"])

    def test_a_call_is_not_mistaken_for_a_declaration(self):
        self.assertIn("not declared", self.method("loadLibrary")["error"])


class SearchTests(ParityBase):
    def test_partial_names(self):
        self.assertEqual(self.search("oncreat", "method"), ["com.app.Caller"])
        self.assertEqual(self.search("listener", "field"), ["com.app.Widget"])
        self.assertEqual(self.search("ode", "class"), ["com.app.Widget.Mode"])
        self.assertEqual(self.ask("search-method", method_name="tapp")["response"], "com.app.Widget.OnTap")

    def test_comments_only(self):
        self.assertEqual(self.search("renamed", "comment"), ["com.app.Widget"])
        self.assertEqual(self.search("loadlibrary", "comment"), [])

    def test_scopes_are_combined(self):
        self.assertEqual(self.search("oncreat", "field,method"), ["com.app.Caller"])
        self.assertEqual(self.search("renamed", "method,comment"), ["com.app.Widget"])

    def test_unknown_scope_is_an_error(self):
        result = self.ask("search-classes-by-keyword", search_term="x", search_in="methods")
        self.assertIn("unknown search_in", result["error"])

    def test_code_reports_a_file_once(self):
        self.assertEqual(self.search("mode", "code"), ["com.app.Caller", "com.app.Widget"])


class XrefTests(ParityBase):
    def test_unknown_targets_are_errors(self):
        for kind, params in (("class", {"class_name": "no.Such"}),
                             ("method", {"class_name": "no.Such", "method_name": "setLogo"}),
                             ("method", {"class_name": "com.app.Widget", "method_name": "nope"}),
                             ("field", {"class_name": "com.app.Widget", "field_name": "nope"})):
            with self.subTest(kind=kind, params=params):
                self.assertIn("error", self.ask(f"xrefs-to-{kind}", **params))

    def test_method_calls(self):
        found = {(r["class"], r["method"], r["match"]) for r in self.refs("method", method_name="setLogo")}
        # Not the comment, the string, the declarations or the two-argument call.
        self.assertEqual(found, {("com.app.Caller", "onCreateView", "likely"),
                                 ("com.app.Widget", "setLogo", "likely"),
                                 ("com.other.Other", "run", "possible")})

    def test_static_and_private_methods(self):
        self.assertEqual([r["class"] for r in self.refs("method", method_name="helper")], ["com.app.Caller"])
        self.assertEqual(self.refs("method", method_name="hidden"), [])

    def test_short_names_stay_in_files_naming_the_class(self):
        result = self.ask("xrefs-to-method", class_name="com.app.Widget", method_name="a")
        self.assertEqual(result["references"], [])
        self.assertIn("too short", result["note"])

    def test_constructor_and_class(self):
        self.assertEqual([(r["class"], r["method"]) for r in self.refs("method", method_name="Widget")],
                         [("com.app.Caller", "")])
        lines = [r["snippet"] for r in self.refs("class")]
        self.assertEqual(len(lines), 2)
        self.assertFalse([s for s in lines if "Mode" in s])
        self.assertEqual(len(self.refs("class", class_name="com.app.Widget$Mode")), 1)

    def test_field_uses(self):
        self.assertEqual([(r["class"], r["method"]) for r in self.refs("field", field_name="cache")],
                         [("com.app.Caller", "onCreateView"), ("com.app.Widget", "setLogo")])


class StringsTests(ParityBase):
    async def test_default_language_and_a_pointer_to_the_rest(self):
        for folder in ("values", "values-fr"):
            path = self.root / "resources/res" / folder / "strings.xml"
            path.parent.mkdir(parents=True)
            path.write_text(f"<resources>{folder}</resources>")
        with patch.object(resource_tools, "get_from_jadx", headless.handle_get):
            result = await resource_tools.get_strings()
        self.assertEqual([i["file"] for i in result["items"]], ["res/values/strings.xml"])
        self.assertIn("get_resource_file", result["note"])


class ScannerTests(unittest.TestCase):
    def test_broken_input_does_not_fail(self):
        for source in ("", "class A {", "}}}", "class A { void f( { }", '"', "/*", "@", "class A { int x = {"):
            with self.subTest(source=source):
                javasource.parse(source)

    def test_mask_keeps_offsets(self):
        self.assertEqual(len(javasource.mask(WIDGET)), len(WIDGET))
        self.assertEqual(javasource.mask(WIDGET).count("\n"), WIDGET.count("\n"))


if __name__ == "__main__":
    unittest.main()
