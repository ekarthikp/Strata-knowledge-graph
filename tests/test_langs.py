"""C, C++, Java and AUTOSAR ARXML on small projects whose bindings are known by construction."""
import os
import shutil
import textwrap

import pytest

from strata.api import Strata
from strata.structure import render_connections

pytest.importorskip("tree_sitter_language_pack")
DATA = os.path.join(os.path.dirname(__file__), "data")


def build(tmp, files: dict[str, str], name: str = "p") -> Strata:
    root = tmp / name
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"))
    kg = Strata(str(tmp / f"{name}.db"))
    kg.index(str(root), name=name, history=False)
    return kg


def edges(kg: Strata, etype: str = "CALLS") -> set[tuple[str, str]]:
    """(source, destination) of every edge of a type, each as `file:name`."""
    q = ("SELECT s.path, s.name, d.path, d.name FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
         "WHERE e.type=? AND d.kind!='external'")
    return {(f"{sp.rsplit('/', 1)[-1]}:{sn}", f"{dp.rsplit('/', 1)[-1]}:{dn}")
            for sp, sn, dp, dn in kg.store.db.execute(q, (etype,))}


# ------------------------------------------------------------------------ C
C_FILES = {
    "inc/api.h": """
        #ifndef API_H
        #define API_H
        #define api_open_file ffopen
        #define CHECKED(x) do { check_status(x); log_line("x"); } while (0)
        int ffopen(const char *name);
        void check_status(int status);
        void log_line(const char *text);
        char **split_words(const char *text);
        #endif
    """,
    "src/open.c": """
        #include "api.h"
        static int helper(int x) { return x + 1; }
        int ffopen(const char *name) { return helper(1); }
        void check_status(int status) { (void)status; }
    """,
    "src/log.c": """
        #include "api.h"
        static int helper(int x) { return x - 1; }
        void log_line(const char *text) { helper(2); }
        char **split_words(const char *text) { return 0; }
    """,
    "inc/fast.h": """
        static int fast_add(int a, int b) { return a + b; }
    """,
    "src/proc.c": """
        #include "fast.h"
        typedef int Processor(int);
        static Processor first, second;
        static int first(int x) { return second(fast_add(x, 1)); }
        static int second(int x) { return x; }
    """,
    "src/main.c": """
        #include "api.h"
        int run(void) {
            int s = api_open_file("a.fits");
            CHECKED(s);
            split_words("a b");
            return helper(3);
        }
        int
        legacy (a, b)
            int a;
            char *b;
        {
            log_line(b);
            return a;
        }
    """,
}


@pytest.fixture(scope="module")
def ckg(tmp_path_factory):
    return build(tmp_path_factory.mktemp("c"), C_FILES)


def test_c_calls_follow_macros_and_respect_static(ckg):
    calls = edges(ckg)
    assert ("main.c:run", "open.c:ffopen") in calls            # through `#define api_open_file ffopen`
    assert ("main.c:run", "open.c:check_status") in calls      # through the body of CHECKED(x)
    assert ("main.c:run", "log.c:log_line") in calls
    assert ("main.c:run", "log.c:split_words") in calls        # `char **f()`: two pointer declarators deep
    assert ("open.c:ffopen", "open.c:helper") in calls and ("log.c:log_line", "log.c:helper") in calls
    assert not any(s == "main.c:run" and d.endswith(":helper") for s, d in calls)  # static: not visible from main.c
    assert ("main.c:legacy", "log.c:log_line") in calls        # an old-style definition is still a function
    assert ("proc.c:first", "proc.c:second") in calls          # declared through a function typedef
    assert ("proc.c:first", "fast.h:fast_add") in calls        # static, but in a header this file includes
    kinds = dict(ckg.store.db.execute("SELECT name, kind FROM nodes WHERE path='src/proc.c'"))
    assert kinds["second"] == "function"


def test_c_header_declares_definitions(ckg):
    decl = edges(ckg, "DECLARES")
    assert {("api.h:api.h", "open.c:ffopen"), ("api.h:api.h", "log.c:log_line")} <= decl
    assert not any(d.endswith(":helper") for _s, d in decl)


def test_connections_between_files(ckg):
    one = ckg.connections("src/main.c")
    assert {g["file"] for g in one["uses"]} >= {"src/open.c", "src/log.c", "inc/api.h"}
    text = render_connections(one)
    assert "run calls ffopen" in text and "includes / imports" in text
    two = ckg.connections("src/main.c", "src/open.c")
    assert {e["to"] for e in two["a_uses_b"]} == {"ffopen", "check_status"}
    far = ckg.connections("src/open.c", "src/log.c")   # no call either way: joined through the header
    assert not far["a_uses_b"] and not far["b_uses_a"]
    assert [h["from"] for h in far["chain"]][0] == "src/open.c" and far["chain"][-1]["to"] == "src/log.c"
    assert "inc/api.h" in {s["file"] for s in far["shared"]} or len(far["chain"]) == 2


# ---------------------------------------------------------------------- C++
CPP_FILES = {
    "include/shape.h": """
        #pragma once
        #include <string>
        namespace geo {
        class Shape {
        public:
            virtual ~Shape() {}
            virtual double area() const = 0;
            void describe();
            double scale(double f);
            double scale(double fx, double fy);
        };
        class Circle : public Shape {
        public:
            explicit Circle(double r) : r_(r) {}
            double area() const override { return clamp(r_) * r_; }
            double r_;
        };
        double clamp(double v);
        }
    """,
    "src/shape.cpp": """
        #include "shape.h"
        namespace geo {
        double clamp(double v) { return v; }
        void Shape::describe() { area(); scale(1.0, 2.0); }
        double Shape::scale(double f) { return f; }
        double Shape::scale(double fx, double fy) { return fx * fy; }
        }
    """,
    "src/scene.h": """
        #pragma once
        #include "shape.h"
        #include <memory>
        class Scene {
        public:
            double total();
            geo::Circle first_;
            std::unique_ptr<geo::Shape> extra_;
            geo::Shape* raw_;
        };
    """,
    "src/scene.cpp": """
        #include "scene.h"
        static double twice(double v) { return 2 * v; }
        double Scene::total() {
            geo::Circle local(2.0);
            auto made = new geo::Circle(3.0);
            double sum = first_.area() + extra_->area() + raw_->scale(2.0);
            sum += local.area() + made->area();
            return twice(geo::clamp(sum));
        }
    """,
}


@pytest.fixture(scope="module")
def cppkg(tmp_path_factory):
    return build(tmp_path_factory.mktemp("cpp"), CPP_FILES)


def test_cpp_header_is_read_as_cpp(cppkg):
    langs = dict(cppkg.store.db.execute("SELECT name, lang FROM nodes WHERE kind='module'"))
    assert langs["shape.h"] == "cpp" and langs["scene.h"] == "cpp"


def test_cpp_methods_defined_out_of_line_belong_to_their_class(cppkg):
    members = edges(cppkg, "CONTAINS")
    assert ("shape.h:Shape", "shape.cpp:describe") in members
    assert ("scene.h:Scene", "scene.cpp:total") in members


def test_cpp_calls_resolve_through_declared_types(cppkg):
    db = cppkg.store.db
    rows = db.execute(
        "SELECT s.name, d.name, p.name, d.props FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
        "LEFT JOIN edges c ON c.dst=d.id AND c.type='CONTAINS' LEFT JOIN nodes p ON p.id=c.src AND p.kind='class' "
        "WHERE e.type='CALLS' AND p.name IS NOT NULL").fetchall()
    got = {(s, f"{p}.{d}") for s, d, p, _ in rows}
    assert ("total", "Circle.area") in got       # a field, a local and `new` all typed Circle
    assert ("total", "Shape.area") in got        # through unique_ptr<Shape>
    assert ("total", "Shape.scale") in got       # through a raw pointer field
    assert ("describe", "Shape.area") in got     # implicit this, in a method defined outside the class
    two_args = [pr for s, d, p, pr in rows if s == "describe" and d == "scale"]
    assert len(two_args) == 1 and '"np":[2,2]' in two_args[0]  # the overload that takes two arguments
    calls = edges(cppkg)
    assert ("scene.cpp:total", "shape.cpp:clamp") in calls and ("scene.cpp:total", "scene.cpp:twice") in calls
    assert ("shape.h:area", "shape.cpp:clamp") in calls


# --------------------------------------------------------------------- Java
JAVA_FILES = {
    "src/main/java/com/acme/io/Reader.java": """
        package com.acme.io;
        public class Reader {
            public String next() { return ""; }
            public String next(int count) { return ""; }
            public void close() {}
            public static Reader open(String path) { return new Reader(); }
        }
    """,
    "src/main/java/com/acme/io/Writer.java": """
        package com.acme.io;
        public interface Writer {
            void write(String text);
            void write(Token token);
            default void close() {}
        }
    """,
    "src/main/java/com/acme/io/Token.java": """
        package com.acme.io;
        public class Token {
            public final String text;
            public Token(String text) { this.text = text; }
            public Reader source() { return null; }
        }
    """,
    "src/main/java/com/acme/app/Base.java": """
        package com.acme.app;
        public abstract class Base {
            protected void audit(String what) {}
            protected abstract void run();
        }
    """,
    "src/main/java/com/acme/app/Copier.java": """
        package com.acme.app;
        import com.acme.io.Reader;
        import com.acme.io.Token;
        import com.acme.io.Writer;
        import java.util.List;
        public class Copier extends Base {
            private final Writer out;
            private Reader in;
            private List<String> seen;
            Copier(Writer out) { this.out = out; }
            @Override protected void run() {
                Reader local = Reader.open("x");
                var token = new Token(local.next(3));
                out.write(token);
                out.write("done");
                in.next();
                token.source().close();
                seen.clear();
                audit("copied");
                helper();
                new Inner().go();
            }
            private void helper() {}
            class Inner { void go() { helper(); close(); } }
            void close() {}
        }
    """,
}


@pytest.fixture(scope="module")
def jkg(tmp_path_factory):
    return build(tmp_path_factory.mktemp("java"), JAVA_FILES)


def _java_calls(kg: Strata) -> set[tuple[str, str, str]]:
    q = ("SELECT s.name, p.name, d.name, d.props FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
         "JOIN edges c ON c.dst=d.id AND c.type='CONTAINS' JOIN nodes p ON p.id=c.src WHERE e.type='CALLS'")
    out = set()
    for s, p, d, props in kg.store.db.execute(q):
        import json

        pt = json.loads(props or "{}").get("pt")
        out.add((s, f"{p}.{d}", ",".join(pt) if pt else ""))
    return out


def test_java_calls_resolve_through_declared_types(jkg):
    got = _java_calls(jkg)
    plain = {(s, d) for s, d, _ in got}
    assert ("run", "Reader.open") in plain                 # a static call on an imported class
    assert ("run", "Reader.next", "int") in got            # local typed Reader, the overload taking an argument
    assert ("run", "Reader.next", "") in got               # field typed Reader, the overload taking none
    assert ("run", "Writer.write", "Token") in got         # overloads of equal length, told apart by argument type
    assert ("run", "Writer.write", "String") in got
    assert ("run", "Reader.close") in plain                # through what Token.source() returns
    assert ("run", "Base.audit") in plain                  # inherited
    assert ("run", "Copier.helper") in plain and ("go", "Copier.helper") in plain   # own class; enclosing class
    assert ("go", "Copier.close") in plain
    assert ("run", "Inner.go") in plain
    # `seen` is a java.util.List: its clear() is nobody's here, and must not be guessed
    assert not any(d.endswith(".clear") for _s, d in plain)


# -------------------------------------------------------------------- ARXML
@pytest.fixture(scope="module")
def arkg(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ar")
    shutil.copytree(os.path.join(DATA, "autosar"), tmp / "p" / "model")
    shutil.copytree(os.path.join(DATA, "autosar_src"), tmp / "p" / "src")
    (tmp / "p" / "model" / "split.arxml").write_text(textwrap.dedent("""
        <?xml version="1.0" encoding="UTF-8"?>
        <AUTOSAR xmlns="http://autosar.org/schema/r4.0"><AR-PACKAGES>
          <AR-PACKAGE><SHORT-NAME>Components</SHORT-NAME>
            <REFERENCE-BASES><REFERENCE-BASE><SHORT-LABEL>types</SHORT-LABEL><IS-DEFAULT>true</IS-DEFAULT>
              <PACKAGE-REF DEST="AR-PACKAGE">/Interfaces</PACKAGE-REF></REFERENCE-BASE></REFERENCE-BASES>
            <ELEMENTS><APPLICATION-SW-COMPONENT-TYPE><SHORT-NAME>Controller</SHORT-NAME><PORTS>
              <R-PORT-PROTOTYPE><SHORT-NAME>Extra</SHORT-NAME>
                <REQUIRED-INTERFACE-TREF DEST="SENDER-RECEIVER-INTERFACE" BASE="types">SpeedIf</REQUIRED-INTERFACE-TREF>
              </R-PORT-PROTOTYPE>
              <R-PORT-PROTOTYPE><SHORT-NAME>Missing</SHORT-NAME>
                <REQUIRED-INTERFACE-TREF DEST="SENDER-RECEIVER-INTERFACE">/Vendor/Platform/ClockIf</REQUIRED-INTERFACE-TREF>
              </R-PORT-PROTOTYPE>
            </PORTS></APPLICATION-SW-COMPONENT-TYPE></ELEMENTS>
          </AR-PACKAGE></AR-PACKAGES></AUTOSAR>
    """).strip())
    kg = Strata(str(tmp / "ar.db"))
    kg.index(str(tmp / "p"), name="p", history=False)
    return kg


def _ar(kg: Strata, etype: str) -> set[tuple[str, str]]:
    q = ("SELECT s.qname, s.lang, s.name, d.qname, d.lang, d.name FROM edges e JOIN nodes s ON s.id=e.src "
         "JOIN nodes d ON d.id=e.dst WHERE e.type=?")
    return {((sq if sl == "arxml" else sn), (dq if dl == "arxml" else dn))
            for sq, sl, sn, dq, dl, dn in kg.store.db.execute(q, (etype,))}


def test_arxml_model_edges(arkg):
    assert ("Components.SpeedSensor.SpeedOut", "Interfaces.SpeedIf") in _ar(arkg, "PROVIDES")
    assert ("Components.Controller.SpeedIn", "Interfaces.SpeedIf") in _ar(arkg, "REQUIRES")
    assert ("Components.SpeedSensor.SpeedOut", "Components.Controller.SpeedIn") in _ar(arkg, "CONNECTS")
    assert ("Components.TopLevel.sensor", "Components.SpeedSensor") in _ar(arkg, "INSTANTIATES")
    calls = _ar(arkg, "CALLS")
    assert ("Components.SpeedSensor.IB_SpeedSensor.TE_10ms", "Components.SpeedSensor.IB_SpeedSensor.Run10ms") in calls
    assert ("Components.SpeedSensor.IB_SpeedSensor.Run10ms", "Interfaces.DiagIf.SetEvent") in calls
    assert ("Components.SpeedSensor.IB_SpeedSensor.Run10ms", "Interfaces.SpeedIf.Speed") in _ar(arkg, "WRITES")
    assert ("Components.Controller.IB_Controller.OnSpeed", "Interfaces.SpeedIf.Speed") in _ar(arkg, "READS")
    assert ("Components.Controller.IB_Controller.SetEvent_Server", "Interfaces.DiagIf.SetEvent") in _ar(arkg, "IMPLEMENTS")
    assert ("EcuConfig.Com.ComSignal_Speed", "EcuConfig.Com.ComIPdu_Speed") in _ar(arkg, "REFERENCES")
    sig = arkg.node("/EcuConfig/Com/ComSignal_Speed")
    assert sig["props"]["def"] == "ComSignal" and "ComBitSize = 16" in sig["code"]
    assert arkg.resolve("/Interfaces/SpeedIf").props["ar"] == "SENDER-RECEIVER-INTERFACE"


def test_arxml_split_relative_and_unresolved_references(arkg):
    db = arkg.store.db
    parts = db.execute("SELECT count(*) FROM nodes WHERE qname='Components.Controller' AND lang='arxml'").fetchone()[0]
    assert parts == 2 and ("Components.Controller", "Components.Controller") in _ar(arkg, "SAME_AS")
    assert ("Components.Controller.Extra", "Interfaces.SpeedIf") in _ar(arkg, "REQUIRES")   # relative to a reference base
    ext = db.execute("SELECT d.props FROM edges e JOIN nodes d ON d.id=e.dst JOIN nodes s ON s.id=e.src "
                     "WHERE s.name='Missing' AND e.type='REQUIRES' AND d.kind='external'").fetchone()
    assert ext and "/Vendor/Platform/ClockIf" in ext[0] and "SENDER-RECEIVER-INTERFACE" in ext[0]


def test_arxml_is_linked_to_c_code(arkg):
    calls = _ar(arkg, "CALLS")
    assert ("Components.SpeedSensor.IB_SpeedSensor.Run10ms", "SpeedSensor_Run10ms") in calls   # the runnable's SYMBOL
    assert ("SpeedSensor_Run10ms", "Interfaces.DiagIf.SetEvent") in calls                      # Rte_Call_Diag_SetEvent
    assert ("SpeedSensor_Run10ms", "Interfaces.SpeedIf.Speed") in _ar(arkg, "WRITES")           # Rte_Write_SpeedOut_Speed
    assert ("Controller_OnSpeed", "Interfaces.SpeedIf.Speed") in _ar(arkg, "READS")             # Rte_Read_SpeedIn_Speed
    # AUTOSAR compiler-abstraction macros do not hide the functions or their calls
    assert ("SpeedSensor_Run10ms", "ReadRawSpeed") in calls and ("SpeedSensor_Run10ms", "Filter_Apply") in calls
    assert ("Controller_OnSpeed", "Controller_Limit") in calls
    sig = arkg.node("SpeedSensor_Run10ms")["signature"]
    assert sig.startswith("FUNC(void, SpeedSensor_CODE)")       # shown as written, not as parsed
    chain = arkg.connections("src/Controller.c", "src/SpeedSensor.c")
    assert chain["chain"] and any(h["from"].endswith(".arxml") or h["to"].endswith(".arxml") for h in chain["chain"])
