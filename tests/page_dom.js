// Runs one frontend page in Node, for tests/page.py: a small DOM, the page's own
// <script> files, and a test script. Reads a JSON request on stdin and writes the
// test script's result as JSON. It has no layout and no CSS. A DOM method or a
// selector it does not know throws, so a page can not silently skip work.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const VOID_TAGS = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'wbr']);
const RAW_TEXT_TAGS = new Set(['script', 'style']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', times: '×', copy: '©', bull: '•' };
const TOKEN = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([a-z][\w-]*)\s*>|<([a-z][\w-]*)((?:"[^"]*"|'[^']*'|[^'">])*)>|[^<]+|</gi;
const ATTRIBUTE = /([^\s=/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s]+)))?/g;

function decode(text) {
    return text.replace(/&(#\d+|\w+);/g, (whole, name) => (
        name[0] === '#' ? String.fromCodePoint(Number(name.slice(1))) : ENTITIES[name] ?? whole
    ));
}

class EventTarget {
    listeners = {};
    addEventListener(type, listener) { (this.listeners[type] ??= []).push(listener); }
}

class Node extends EventTarget {
    parentNode = null;
    childNodes = [];
    get parentElement() { return this.parentNode instanceof Element ? this.parentNode : null; }
    get firstChild() { return this.childNodes[0] || null; }
    get textContent() { return this.childNodes.map((node) => node.textContent).join(''); }
    set textContent(text) { this.replaceChildren(String(text)); }
    get innerText() { return this.textContent; }
    set innerText(text) { this.textContent = text; }
    remove() {
        if (this.parentNode) this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1);
        this.parentNode = null;
    }
    insertBefore(node, reference) {
        node.remove();
        const index = reference ? this.childNodes.indexOf(reference) : this.childNodes.length;
        if (index < 0) throw new Error('insertBefore: the reference is not a child');
        this.childNodes.splice(index, 0, node);
        node.parentNode = this;
        return node;
    }
    appendChild(node) { return this.insertBefore(node, null); }
    append(...nodes) { nodes.forEach((node) => this.appendChild(node instanceof Node ? node : new Text(String(node)))); }
    replaceChildren(...nodes) {
        [...this.childNodes].forEach((node) => node.remove());
        this.append(...nodes);
    }
    contains(node) {
        for (; node; node = node.parentNode) if (node === this) return true;
        return false;
    }
    descendants() { return this.childNodes.flatMap((node) => (node instanceof Element ? [node, ...node.descendants()] : [])); }
    querySelectorAll(selector) {
        const matches = compileSelector(selector);
        return this.descendants().filter(matches);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

class Text extends Node {
    constructor(data) { super(); this.data = data; }
    get textContent() { return this.data; }
}

class Style {
    set cssText(text) {
        for (const declaration of text.split(';')) {
            const [name, ...value] = declaration.split(':');
            if (value.length) this[name.trim().replace(/-(\w)/g, (_, letter) => letter.toUpperCase())] = value.join(':').trim();
        }
    }
}

class Element extends Node {
    attributes = {};
    style = new Style();
    inert = false;
    constructor(tag) { super(); this.tag = tag.toLowerCase(); }
    get tagName() { return this.tag.toUpperCase(); }
    getAttribute(name) { return this.attributes[name] ?? null; }
    hasAttribute(name) { return name in this.attributes; }
    removeAttribute(name) { delete this.attributes[name]; }
    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === 'style') this.style.cssText = String(value);
    }
    set innerHTML(html) {
        this.replaceChildren();
        parseInto(this, String(html));
    }
    get innerHTML() { throw new Error('page_dom.js: reading innerHTML is not supported'); }
    get classList() {
        const names = () => this.className.split(/\s+/).filter(Boolean);
        const set = (list) => { this.className = list.join(' '); };
        const list = {
            contains: (name) => names().includes(name),
            add: (...added) => set([...new Set([...names(), ...added])]),
            remove: (...removed) => set(names().filter((name) => !removed.includes(name))),
            toggle: (name, force = !list.contains(name)) => { list[force ? 'add' : 'remove'](name); return force; },
        };
        return list;
    }
    matches(selector) { return compileSelector(selector)(this); }
    closest(selector) {
        const matches = compileSelector(selector);
        for (let node = this; node instanceof Element; node = node.parentNode) if (matches(node)) return node;
        return null;
    }
    focus() { this.ownerDocument.activeElement = this; }
}
for (const [property, attribute] of Object.entries({
    id: 'id', className: 'class', title: 'title', src: 'src', alt: 'alt', href: 'href', value: 'value', tabIndex: 'tabindex',
})) {
    Object.defineProperty(Element.prototype, property, {
        get() {
            const value = this.getAttribute(attribute);
            return property === 'tabIndex' ? Number(value ?? -1) : value ?? '';
        },
        set(value) { this.setAttribute(attribute, value); },
    });
}

// Supports tag, #id, .class, [name], [name="value"] and [name^="value"], descendants and commas.
function compileSelector(selector) {
    const alternatives = selector.split(',').map((alternative) => alternative.trim().split(/\s+/).map((compound) => {
        const tests = [];
        const rest = compound.replace(/^[a-z][\w-]*|#[\w-]+|\.[\w-]+|\[([\w-]+)(?:(\^?=)"([^"\]]*)")?\]/gi, (part, name, operator, value) => {
            if (part[0] === '#') tests.push((element) => element.id === part.slice(1));
            else if (part[0] === '.') tests.push((element) => element.classList.contains(part.slice(1)));
            else if (part[0] !== '[') tests.push((element) => element.tag === part.toLowerCase());
            else if (!operator) tests.push((element) => element.hasAttribute(name));
            else if (operator === '=') tests.push((element) => element.getAttribute(name) === value);
            else tests.push((element) => (element.getAttribute(name) ?? '').startsWith(value));
            return '';
        });
        if (rest || !tests.length) throw new Error(`page_dom.js: selector not supported: ${selector}`);
        return (element) => tests.every((test) => test(element));
    }));
    return (element) => alternatives.some((compounds) => {
        if (!compounds.at(-1)(element)) return false;
        let index = compounds.length - 2;
        for (let node = element.parentNode; index >= 0 && node instanceof Element; node = node.parentNode) {
            if (compounds[index](node)) index -= 1;
        }
        return index < 0;
    });
}

function parseInto(root, html) {
    let parent = root;
    TOKEN.lastIndex = 0;
    const tokens = new RegExp(TOKEN);
    for (let token; (token = tokens.exec(html));) {
        const [text, closed, opened, attributes] = token;
        if (/^<!/.test(text)) continue;
        if (closed) {
            let node = parent;
            while (node !== root && node.tag !== closed.toLowerCase()) node = node.parentNode;
            if (node !== root) parent = node.parentNode;
        } else if (opened) {
            const element = root.ownerDocument.createElement(opened);
            for (const [, name, double, single, bare] of attributes.replace(/\/\s*$/, '').matchAll(ATTRIBUTE)) {
                element.setAttribute(name.toLowerCase(), decode(double ?? single ?? bare ?? ''));
            }
            parent.appendChild(element);
            if (RAW_TEXT_TAGS.has(element.tag)) {
                const end = html.toLowerCase().indexOf(`</${element.tag}`, tokens.lastIndex);
                element.append(html.slice(tokens.lastIndex, end));
                tokens.lastIndex = end;
            } else if (!VOID_TAGS.has(element.tag)) {
                parent = element;
            }
        } else {
            parent.append(decode(text));
        }
    }
}

class Document extends Node {
    activeElement = null;
    title = '';
    get ownerDocument() { return this; }
    get body() { return this.querySelector('body'); }
    getElementById(id) { return this.descendants().find((element) => element.id === id) || null; }
    createTextNode(text) { return new Text(String(text)); }
    createElement(tag) {
        const element = new Element(tag);
        element.ownerDocument = this;
        return element;
    }
}

const flat = (node) => node.textContent.replace(/\s+/g, ' ').trim();

async function main() {
    const request = JSON.parse(fs.readFileSync(0, 'utf8'));
    const document = new Document();
    parseInto(document, request.html);

    const errors = [];
    const requests = [];
    const storage = (values) => ({ getItem: (key) => values[key] ?? null, setItem: (key, value) => { values[key] = String(value); } });
    const window = Object.assign(new EventTarget(), {
        document,
        innerWidth: request.width,
        location: { pathname: request.path, href: request.path, reload() { this.reloaded = true; } },
        history: { pushState() {} },
        localStorage: storage(request.storage),
        sessionStorage: storage({}),
        // Timers only refresh relative times, poll, hide the toast or animate bars.
        setTimeout: () => 0,
        clearTimeout() {},
        setInterval: () => 0,
        console: { log() {}, warn: (...args) => errors.push(args.map(String).join(' ')), error: (...args) => errors.push(args.map(String).join(' ')) },
        async fetch(url) {
            requests.push(url);
            const known = Object.keys(request.fetch).find((prefix) => url.split('?')[0] === prefix);
            if (known === undefined) throw new Error(`the test has no response for ${url}`);
            return { ok: true, status: 200, json: async () => structuredClone(request.fetch[known]) };
        },
    });
    window.window = window;
    window.addEventListener = EventTarget.prototype.addEventListener.bind(window);
    vm.createContext(window);
    if (request.now) {
        vm.runInContext(`{
            const RealDate = Date, now = RealDate.parse(${JSON.stringify(request.now)});
            globalThis.Date = class Date extends RealDate {
                constructor(...args) { super(...(args.length ? args : [now])); }
                static now() { return now; }
            };
        }`, window);
    }

    function dispatch(target, type, init = {}) {
        let stopped = false;
        const event = {
            type, target, defaultPrevented: false, ...init,
            preventDefault() { this.defaultPrevented = true; },
            stopPropagation() { stopped = true; },
        };
        const route = [];
        for (let node = target; node; node = node.parentNode) route.push(node);
        if (target !== window) route.push(window);
        for (const node of route) {
            for (const listener of node.listeners[type] || []) listener.call(node, event);
            if (stopped) break;
        }
        return event;
    }

    const page = {
        requests,
        text: flat,
        settle: () => new Promise((resolve) => { setImmediate(resolve); }),
        // The innermost element showing exactly this text.
        byText(text, root = document) {
            const found = root.descendants().filter((element) => flat(element) === text);
            if (!found.length) throw new Error(`no element shows "${text}"`);
            return found.find((element) => !element.descendants().some((child) => found.includes(child)));
        },
        async click(element) { dispatch(element, 'click'); await page.settle(); },
        press: (element, key) => dispatch(element, 'keydown', { key }).defaultPrevented,
        swipe(dx, dy = 0, target = document.body) {
            const at = (x, y) => [{ clientX: x, clientY: y }];
            dispatch(target, 'touchstart', { touches: at(200, 300), changedTouches: at(200, 300) });
            dispatch(target, 'touchend', { touches: [], changedTouches: at(200 + dx, 300 + dy) });
        },
        resize(width) { window.innerWidth = width; dispatch(window, 'resize'); },
        visible(element) {
            for (let node = element; node instanceof Element; node = node.parentNode) if (node.style.display === 'none') return false;
            return true;
        },
    };

    for (const script of document.querySelectorAll('script[src]')) {
        const file = path.join(request.frontend, script.src.split('?')[0]);
        vm.runInContext(fs.readFileSync(file, 'utf8'), window, { filename: file });
    }
    dispatch(document, 'DOMContentLoaded');
    await page.settle();
    const result = await vm.runInContext(`(async (page) => {${request.script}\n})`, window)(page);
    // The pages catch their own failures and log them, which would hide a broken test.
    if (errors.length) throw new Error(`the page logged: ${errors.join('\n')}`);
    process.stdout.write(JSON.stringify(result ?? null));
}

main().catch((error) => {
    process.stderr.write(String(error.stack || error));
    process.exitCode = 1;
});
