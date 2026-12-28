// Tests for the "count filled for you" rules in service/pwa/index.html (the part between
// the qty-core markers): no browser, no network. Run from the repo root:
//     node tests/test_qty.js
// Exit 0 only if every check passed.
const fs = require("fs");
const path = require("path");
const html = fs.readFileSync(process.argv[2] || path.join(__dirname, "..", "service", "pwa", "index.html"), "utf8");
const core = html.split("// <qty-core>")[1].split("// </qty-core>")[0];
let pass = 0, fail = 0;
const check = (name, ok, detail) => { ok ? pass++ : fail++; console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  " + JSON.stringify(detail))); };

// A fresh stow form: the quantity box at 1, the note under it, nothing else on the page.
function form(){
  const hint = { innerHTML: "", buttons: [],
    querySelectorAll(){ return this.buttons; } };
  const qtyEl = { value: "1" };
  const $ = sel => sel === "#qtyHint" ? hint : null;
  const esc = s => String(s);
  let saves = 0;
  const saveLabel = () => { saves++; };
  const api = new Function("$", "esc", "saveLabel", "qtyEl",
    "//" + core + "; return {offerQty, dropQty, qtyNote, " +
    "typed(v){ qtyEl.value = String(v); qtyTyped = true; qtyNote(); }, " +
    "stocked(){ qtyHasStock = true; qtyNote(); }, src(){ return qtySrc; }};")($, esc, saveLabel, qtyEl);
  return { api, qtyEl, hint, saves: () => saves };
}

let f = form();
f.api.offerQty("order", 20, "from the order: 2 bought x 10 in a pack");
check("an order's count fills the box", f.qtyEl.value === "20", f.qtyEl.value);
check("and the note says where it came from", f.hint.innerHTML.includes("<b>20</b> from the order: 2 bought x 10 in a pack"), f.hint.innerHTML);
check("and says it can be changed", f.hint.innerHTML.includes("Change the number if it is wrong."), f.hint.innerHTML);
f.api.offerQty("label", 10, 'from the label: "10 PCS"');
check("the label beats the order", f.qtyEl.value === "10", f.qtyEl.value);
check("the order's count stays one tap away", f.hint.innerHTML.includes('data-n="20"') && f.hint.innerHTML.includes("use 20"), f.hint.innerHTML);
f.api.dropQty("order");
check("un-linking the order leaves the label's count alone", f.qtyEl.value === "10" && !f.hint.innerHTML.includes("use 20"), [f.qtyEl.value, f.hint.innerHTML]);

f = form();
f.api.offerQty("order", 20, "from the order");
f.api.dropQty("order");
check("un-linking the only source puts the box back to 1", f.qtyEl.value === "1" && f.hint.innerHTML === "", [f.qtyEl.value, f.hint.innerHTML]);

f = form();
f.api.typed(7);
f.api.offerQty("label", 10, "from the label");
f.api.offerQty("order", 20, "from the order");
check("a number the operator typed is never replaced", f.qtyEl.value === "7", f.qtyEl.value);
check("both counts are still offered", f.hint.innerHTML.includes("use 10") && f.hint.innerHTML.includes("use 20"), f.hint.innerHTML);
f.api.dropQty("order");
check("and un-linking does not touch a typed number", f.qtyEl.value === "7", f.qtyEl.value);

f = form();
f.api.stocked();
f.api.offerQty("label", 10, "from the label");
check("a part that already has stock is never filled on its own", f.qtyEl.value === "1", f.qtyEl.value);
check("its count is offered as a button instead", f.hint.innerHTML.includes("use 10"), f.hint.innerHTML);

f = form();
for(const bad of [0, -3, null, undefined, "", "abc", NaN]) f.api.offerQty("label", bad, "x");
check("no count, zero or junk fills nothing and shows nothing", f.qtyEl.value === "1" && f.hint.innerHTML === "", [f.qtyEl.value, f.hint.innerHTML]);
f.api.offerQty("order", 4.6, "from the order");
check("a fractional count is rounded to a whole number", f.qtyEl.value === "5", f.qtyEl.value);
f.api.offerQty("order", 0, "x");
check("a source that stops giving a count is withdrawn", !f.api.src().order && f.hint.innerHTML === "", f.api.src());

console.log(`\n${pass}/${pass + fail} passed`);
process.exit(fail ? 1 : 0);
