// Runs webui.SCRIPT against a tiny fake page with one form[data-confirm].
// argv: script file, passphrase value, confirm answer (yes/no).
const [, , srcFile, pass, answer] = process.argv;
const box = { checked: false, required: true };
const boxLabel = { hidden: false };
const warning = { hidden: false };
const listeners = {};
const field = { value: pass, addEventListener: (e, f) => { listeners[e] = f; } };
let onSubmit = null;
const form = {
  dataset: { confirm: 'ASK', confirmWhenEmpty: 'passphrase' },
  elements: { passphrase: field },
  querySelector: (q) => (q.includes('input') ? box : boxLabel),
  addEventListener: (e, f) => { if (e === 'submit') onSubmit = f; },
};
globalThis.document = {
  body: { dataset: {} },
  documentElement: { setAttribute() {}, getAttribute() {} },
  getElementById: (id) => (id === 'plain-text-warning' ? warning : null),
  querySelectorAll: (q) => (q === 'form[data-confirm]' ? [form] : []),
};
let asked = 0;
globalThis.window = { confirm: () => { asked++; return answer === 'yes'; } };
globalThis.fetch = async () => ({});
eval(require('fs').readFileSync(srcFile, 'utf8'));
const out = { hiddenBox: boxLabel.hidden, required: box.required,
              warningHidden: warning.hidden };
let prevented = false;
onSubmit({ preventDefault: () => { prevented = true; } });
out.asked = asked; out.prevented = prevented; out.checked = box.checked;
field.value = 'x'.repeat(12);
listeners.input();
out.warningAfterTyping = warning.hidden;
console.log(JSON.stringify(out));
