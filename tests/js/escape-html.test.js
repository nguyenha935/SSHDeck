const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const JS = path.join(__dirname, '../../static/js');
const read = file => fs.readFileSync(path.join(JS, file), 'utf8');

function load() {
    const window = {};
    vm.runInNewContext(read('escape-html.js'), { window });
    return window.escapeHtml;
}

test('text that would end an attribute or open a tag is encoded', () => {
    const escapeHtml = load();
    const encoded = escapeHtml(`a<b> & "c" 'd'`);
    assert.equal(encoded, 'a&#60;b&#62; &#38; &#34;c&#34; &#39;d&#39;');
    assert.equal(escapeHtml('Tệp mới · 文件'), 'Tệp mới · 文件');
});

test('nothing becomes an empty string, a number keeps its digits', () => {
    const escapeHtml = load();
    assert.deepEqual([null, undefined, '', 0].map(escapeHtml), ['', '', '', '0']);
});

test('there is one escaper, and it loads before the files that use it', () => {
    const own = fs.readdirSync(JS).filter(file => file.endsWith('.js'));
    // The old copies returned the innerHTML of a scratch element.
    assert.deepEqual(own.filter(file => /return \w+\.innerHTML;/.test(read(file))), []);
    const page = fs.readFileSync(path.join(JS, '../../templates/index.html'), 'utf8');
    const at = file => page.indexOf(`filename='js/${file}'`);
    for (const user of ['command-library.js', 'files-browser.js', 'sftp-file-manager.js', 'app.js']) {
        assert.ok(at('escape-html.js') > 0 && at('escape-html.js') < at(user), user);
    }
});
