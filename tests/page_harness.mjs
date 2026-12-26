// A small stand-in for react, react/jsx-runtime and @hermes/plugin-sdk: enough to mount the real
// desktop/plugin.js in plain node and use it like a person with a mouse or a keyboard.
//
// Kept from the real libraries, because the dialogs depend on it:
// - hooks keep their state per component instance; effects run after a render and clean up;
// - a keydown bubbles through every ancestor's handler; Enter or Space on an enabled button clicks it
//   unless a handler called preventDefault; a disabled button gets no click;
// - Desktop's ConfirmDialog confirms on Enter and Space from anywhere inside it, Cancel included, and
//   opens on its confirm button (apps/desktop/src/components/ui/confirm-dialog.tsx);
// - a Radix dialog closes on Escape and, without onOpenAutoFocus, opens on its first control.
// Layout, focus traps, portals and polling are not reproduced.

globalThis.window = {
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {}, open: () => null,
  localStorage: { getItem: () => null, setItem: () => {} }
}

// ── react ────────────────────────────────────────────────────────────────────────────────────────
const instances = new Map()
const hosts = new Map()
let visited, effects, current, hookIndex, root, queued = false, tree = [], focused = null

export const jsx = (type, props, key) => ({ type, props: props || {}, key: key === undefined ? null : key })
export const jsxs = jsx

export class Component {
  constructor(props) { this.props = props; this.state = {} }
  setState(next) { this.state = { ...this.state, ...next }; schedule() }
}

function slot(make) {
  const inst = current, i = hookIndex++
  if (!(i in inst.hooks)) inst.hooks[i] = make()
  return inst.hooks[i]
}
export function useState(init) {
  const s = slot(() => ({ value: typeof init === 'function' ? init() : init }))
  s.set = s.set || (next => { s.value = typeof next === 'function' ? next(s.value) : next; schedule() })
  return [s.value, s.set]
}
export const useRef = value => slot(() => ({ current: value }))
export function useEffect(fn, deps) {
  const s = slot(() => ({}))
  if (s.deps && deps && deps.every((v, i) => Object.is(v, s.deps[i]))) return
  s.deps = deps
  effects.push(() => { if (s.cleanup) s.cleanup(); s.cleanup = fn() })
}

function expand(node, path, parent) {
  if (node == null || typeof node === 'boolean') return []
  if (typeof node !== 'object') return [String(node)]
  if (Array.isArray(node)) return node.flatMap((c, i) => expand(c, path + '/' + (c && c.key != null ? 'k' + c.key : i), parent))
  if (typeof node.type === 'function') {
    const id = path + ':' + node.type.name
    const isClass = node.type.prototype instanceof Component
    if (!instances.has(id)) instances.set(id, { hooks: [], obj: isClass ? new node.type(node.props) : null })
    const inst = instances.get(id)
    visited.add(id)
    if (isClass) { inst.obj.props = node.props; return expand(inst.obj.render(), id, parent) }
    const saved = [current, hookIndex]
    ;[current, hookIndex] = [inst, 0]
    const out = node.type(node.props)
    ;[current, hookIndex] = saved
    return expand(out, id, parent)
  }
  const id = path + '>' + node.type
  if (!hosts.has(id)) { const h = { type: node.type }; h.focus = () => { focused = h }; hosts.set(id, h) }
  const host = hosts.get(id)
  visited.add(id)
  Object.assign(host, { props: node.props, parent })
  if (node.props.ref) node.props.ref.current = host
  host.children = expand(node.props.children, id, host)
  return [host]
}

function render() {
  visited = new Set()
  effects = []
  tree = expand(root, 'root', null)
  for (const [id, h] of hosts) if (!visited.has(id)) { hosts.delete(id); if (focused === h) focused = null }
  for (const [id, inst] of instances) {
    if (visited.has(id)) continue
    for (const h of inst.hooks) if (h.cleanup) h.cleanup()
    instances.delete(id)
  }
  for (const fn of effects) fn()
}
function schedule() {
  if (queued || !root) return
  queued = true
  queueMicrotask(() => { queued = false; render() })
}
export function mount(element) { root = element; instances.clear(); hosts.clear(); cache.clear(); focused = null; render(); return settle() }
export async function settle() { for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0)) }

// ── @hermes/plugin-sdk ───────────────────────────────────────────────────────────────────────────
export function atom(value) {
  const ls = new Set()
  return { get: () => value, set: v => { value = v; ls.forEach(l => l(v)); schedule() }, listen: l => (ls.add(l), () => ls.delete(l)) }
}
export const useValue = a => a.get()

const cache = new Map()
const entry = key => {
  const k = JSON.stringify(key)
  if (!cache.has(k)) cache.set(k, {})
  return cache.get(k)
}
export function useQuery({ queryKey, queryFn, enabled }) {
  const e = entry(queryKey)
  const fetch = () => queryFn().then(data => { e.data = data; e.error = null }, error => { e.error = error }).then(schedule)
  if (enabled !== false && !e.asked) { e.asked = true; void fetch() }
  return { data: e.data, error: e.error, isError: Boolean(e.error), isLoading: enabled !== false && !e.data && !e.error, dataUpdatedAt: Date.now(), refetch: fetch }
}
const client = {
  getQueryData: key => entry(key).data,
  setQueryData: (key, data) => { entry(key).data = typeof data === 'function' ? data(entry(key).data) : data; schedule() },
  invalidateQueries: async () => {}
}
export const useQueryClient = () => client

const UI_ONLY = ['variant', 'size', 'spinning', 'tone', 'sizing', 'className', 'onOpenAutoFocus', 'onOpenChange', 'showCloseButton']
const strip = props => Object.fromEntries(Object.entries(props).filter(([k]) => !UI_ONLY.includes(k)))
const pass = tag => props => jsx(tag, strip(props))
const wrap = ({ children }) => jsx('div', { children })
export const Button = pass('button')
export const Badge = pass('span')
export const Codicon = () => null
export const DisclosureCaret = () => null
export const Skeleton = pass('div')
export const Input = pass('input')
export const SearchField = () => jsx('input', {})
export const DropdownMenu = wrap
export const DropdownMenuTrigger = wrap
export const DropdownMenuContent = () => null
export const DropdownMenuItem = wrap
export const Tip = wrap
export const EmptyState = ({ title, description }) => jsx('div', { children: [title, ' ', description] })
export const ErrorState = EmptyState
export const Switch = ({ checked, onCheckedChange }) => jsx('button', { role: 'switch', onClick: () => onCheckedChange(!checked) })
export const ToggleRow = ({ label, checked, onChange }) => jsx('div', { children: [label, jsx(Switch, { checked, onCheckedChange: onChange })] })
export const SegmentedControl = ({ options, onChange }) => jsx('div', { children: options.map(o => jsx('button', { onClick: () => onChange(o.id), children: o.label }, o.id)) })

export const Dialog = ({ open, onOpenChange, children }) => open
  ? jsx('div', { onKeyDown: e => { if (e.key === 'Escape') onOpenChange(false) }, children }) : null
export function DialogContent(props) {
  const box = useRef(null)
  useEffect(() => {
    let prevented = false
    if (props.onOpenAutoFocus) props.onOpenAutoFocus({ preventDefault: () => { prevented = true } })
    const first = find(n => ['button', 'input'].includes(n.type), [box.current])[0]
    if (!prevented && first) first.focus()
  }, [])
  return jsx('div', { ...strip(props), role: 'dialog', ref: box })
}
export const DialogHeader = pass('div')
export const DialogFooter = pass('div')
export const DialogTitle = pass('h2')
export const DialogDescription = pass('p')
export function ConfirmDialog({ open, title, description, children, confirmLabel, onConfirm, onClose }) {
  const confirm = useRef(null)
  const run = () => Promise.resolve(onConfirm()).then(onClose, () => {})
  return jsx(Dialog, { open, onOpenChange: onClose, children: jsx(DialogContent, {
    onOpenAutoFocus: e => { e.preventDefault(); confirm.current.focus() },
    onKeyDown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); run() } },
    children: [jsx('h2', { children: title }), jsx('p', { children: description }), children,
      jsx('button', { onClick: onClose, children: 'Cancel' }), jsx('button', { onClick: run, ref: confirm, children: confirmLabel })]
  }) })
}

export const ROUTES_AREA = 'routes'
export const SIDEBAR_NAV_AREA = 'sidebar.nav'
export const PALETTE_AREA = 'palette'
export const notes = []
export const host = { state: { profile: atom('default'), connectionId: atom('local') }, navigate: () => {}, notify: n => notes.push(n), request: async () => ({}) }

// ── the person ───────────────────────────────────────────────────────────────────────────────────
export const text = n => (typeof n === 'string' ? n : n.children.map(text).join(''))
export const find = (test, nodes = tree) => nodes.flatMap(n => (typeof n === 'string' ? [] : [...(test(n) ? [n] : []), ...find(test, n.children)]))
export const dialog = () => find(n => n.props.role === 'dialog')[0] || null
export const button = (label, nodes) => find(n => n.type === 'button' && text(n).trim() === label, nodes)[0]
export const focusText = () => (focused ? focused.props['data-test'] || text(focused).trim() : null)

function fire(node, type, key) {
  if (type === 'onClick' && node.props.disabled) return
  let stopped = false, prevented = false
  const event = { key, target: node, stopPropagation: () => { stopped = true }, preventDefault: () => { prevented = true } }
  for (let n = node; n && !stopped; n = n.parent) if (n.props[type]) n.props[type](event)
  if (type === 'onKeyDown' && !prevented && node.type === 'button' && (key === 'Enter' || key === ' ')) fire(node, 'onClick')
}
export const click = node => { fire(node, 'onClick'); return settle() }
export const press = (node, key) => { node.focus(); fire(node, 'onKeyDown', key); return settle() }
export const type = (node, value) => { node.props.onChange({ target: { value } }); return settle() }
