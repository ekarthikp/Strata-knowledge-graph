"""Rust resolution on a small Cargo workspace whose bindings are known by construction."""
import textwrap

import pytest

from strata.api import Strata

pytest.importorskip("tree_sitter_language_pack")

FILES = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/core", "crates/app"]\n',
    "crates/core/Cargo.toml": '[package]\nname = "shop-core"\nversion = "0.1.0"\n',
    "crates/core/src/lib.rs": """
        pub mod money;
        pub mod store;
        pub use self::money::Money;
        pub fn version() -> u32 { 1 }
    """,
    "crates/core/src/money.rs": """
        pub struct Money { pub cents: i64 }
        impl Money {
            pub fn new(cents: i64) -> Self { Money { cents } }
            pub fn add(&self, other: &Money) -> Money { Money::new(self.cents + other.cents) }
            pub fn is_zero(&self) -> bool { self.cents == 0 }
        }
        pub fn parse_money(s: &str) -> Option<Money> { None }
    """,
    "crates/core/src/store.rs": """
        use crate::money::{self, Money};
        pub trait Ledger { fn record(&mut self, m: &Money); }
        pub struct Wallet(Money);
        pub struct Store { pub total: Money, items: Vec<Money> }
        impl Store {
            pub fn open() -> Result<Store, String> { Err(String::new()) }
            pub fn total(&self) -> &Money { &self.total }
            pub fn checkout(&mut self, extra: &Money) -> bool {
                let sum = self.total.add(extra);
                let parsed = money::parse_money("1").unwrap();
                helper();
                assert!(parsed.is_zero());
                sum.is_zero()
            }
        }
        impl Wallet { pub fn empty(&self) -> bool { self.0.is_zero() } }
        impl Ledger for Store { fn record(&mut self, m: &Money) { self.checkout(m); } }
        fn helper() {}
        #[cfg(test)]
        mod tests {
            use super::*;
            fn fixture() -> Store { Store::open().unwrap() }
            #[test]
            fn checks_out() { fixture().checkout(&Money::new(1)); }
        }
    """,
    "crates/app/Cargo.toml": '[package]\nname = "shop-app"\nversion = "0.1.0"\n[dependencies]\nshop-core = { path = "../core" }\n',
    "crates/app/src/main.rs": """
        use shop_core::store::{Ledger, Store};
        use shop_core::Money;
        use std::collections::HashMap;
        mod report;
        fn main() {
            let mut store = Store::open().unwrap();
            let tip = Money::new(5);
            store.checkout(&tip);
            store.record(&tip);
            let seen: HashMap<String, u32> = HashMap::new();
            seen.is_empty();
            report::print(store.total().is_zero());
            shop_core::version();
        }
    """,
    "crates/app/src/report.rs": """
        pub fn print(zero: bool) { let _ = add(1, 2); }
        fn add(a: i32, b: i32) -> i32 { a + b }
    """,
}


@pytest.fixture(scope="module")
def kg(tmp_path_factory):
    root = tmp_path_factory.mktemp("rustws")
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
    g = Strata(str(root / "g.db"))
    g.index(str(root), name="ws", history=False)
    yield g
    g.close()


def edges(kg, etype: str, caller: str) -> set[str]:
    rows = kg.store.db.execute(
        "SELECT b.uid FROM edges e JOIN nodes a ON a.id=e.src JOIN nodes b ON b.id=e.dst "
        "WHERE e.type=? AND a.uid LIKE ?", (etype, "%" + caller)).fetchall()  # fmt: skip
    return {r[0].split(":", 1)[1] for r in rows}


def calls(kg, caller: str) -> set[str]:
    return edges(kg, "CALLS", caller)


def test_workspace_crate_is_not_external(kg):
    got = calls(kg, "main.rs::main")
    assert "crates/core/src/store.rs::Store.open" in got  # `use shop_core::store::Store` across crates
    assert "crates/core/src/money.rs::Money.new" in got  # through the `pub use self::money::Money` facade
    assert "crates/core/src/lib.rs::version" in got  # fully qualified `shop_core::version()`
    pk = {r[0] for r in kg.store.db.execute("SELECT name FROM nodes WHERE kind='package'")}
    assert "shop_core" not in pk and "std" in pk


def test_locals_are_typed_through_constructors_and_results(kg):
    got = calls(kg, "main.rs::main")
    assert "crates/core/src/store.rs::Store.checkout" in got  # let store = Store::open().unwrap()
    assert "crates/core/src/store.rs::Store.record" in got  # trait method implemented for Store
    assert "crates/core/src/money.rs::Money.is_zero" in got  # store.total().is_zero(): typed through a return
    assert not any(u.endswith(".is_empty") for u in got)  # HashMap is not ours: no guess


def test_module_paths_fields_and_macros(kg):
    got = calls(kg, "store.rs::Store.checkout")
    assert "crates/core/src/money.rs::Money.add" in got  # self.total.add(): field type
    assert "crates/core/src/money.rs::parse_money" in got  # money::parse_money(): module alias from `use ..::{self}`
    assert "crates/core/src/store.rs::helper" in got  # bare call binds to the function, never to a method
    assert "crates/core/src/money.rs::Money.is_zero" in got  # inside assert!(..) and on a typed local
    assert "crates/core/src/money.rs::Money.is_zero" in calls(kg, "store.rs::Wallet.empty")  # tuple struct `self.0`
    assert "crates/app/src/report.rs::print" in calls(kg, "main.rs::main")  # `mod report;` + report::print()
    assert calls(kg, "report.rs::print") == {"crates/app/src/report.rs::add"}  # not Money.add


def test_inline_test_module_sees_its_parent(kg):
    assert "crates/core/src/store.rs::Store.open" in calls(kg, "store.rs::tests.fixture")
    got = calls(kg, "store.rs::tests.checks_out")
    assert {"crates/core/src/store.rs::tests.fixture", "crates/core/src/store.rs::Store.checkout"} <= got


def test_trait_implementation_edge(kg):
    assert edges(kg, "IMPLEMENTS", "store.rs::Store") == {"crates/core/src/store.rs::Ledger"}
