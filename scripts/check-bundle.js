// Asserts the built Shell bundles stay UI only (ADR 0002): no HTTP client, no file writes, no prod
// dev hooks or provider transport URLs, and no synchronous main-loop I/O in `dist/extension.js`.
// Providers, conversations, settings, and logs belong to the runtime. Run after `npm run build`.
import { readFileSync } from 'node:fs';

const FORBIDDEN_ALL = [
    ['gi://Soup', 'HTTP client (providers are called by the runtime)'],
    ['file_set_contents', 'file write'],
    ['replace_contents', 'file write'],
    ['replace_async', 'file write'],
    ['create_async', 'file write'],
    ['delete_async', 'file delete'],
    ['trash_async', 'file delete'],
    ['move_async', 'file move'],
    ['make_directory_with_parents', 'directory creation'],
    ['mkdir_with_parents', 'directory creation'],
    ['append_to', 'file write'],
    ['create_readwrite', 'file write'],
    ['MEI_DEV_HOOKS', 'dev hooks in production bundle'],
    ['devHooks.js', 'dev hooks module import in production bundle'],
    ['com.andystmc.MeiDev', 'dev hooks D-Bus interface in production bundle'],
    ['api.openai.com', 'provider transport URL in UI bundle'],
    ['api.anthropic.com', 'provider transport URL in UI bundle'],
    ['generativelanguage.googleapis.com', 'provider transport URL in UI bundle'],
];

// Synchronous blocking APIs that freeze the GNOME Shell compositor main loop.
const FORBIDDEN_SHELL_SYNC = [
    ['.load_contents(', 'synchronous file read on Shell main loop'],
    ['.query_info(', 'synchronous file stat on Shell main loop'],
    ['.enumerate_children(', 'synchronous directory walk on Shell main loop'],
    ['spawn_command_line_sync', 'synchronous subprocess on Shell main loop'],
    ['.call_sync(', 'synchronous D-Bus call on Shell main loop'],
    ['new_from_file(', 'synchronous image decode on Shell main loop'],
    ['.write_all(', 'synchronous stream write on Shell main loop'],
    ['.flush(', 'synchronous stream flush on Shell main loop'],
    ['.get_if_exited(', 'unchecked Gio.Subprocess exit status without wait_async'],
];

let failures = 0;
for (const bundle of ['dist/extension.js', 'dist/prefs.js', 'dist/dropWindow.js']) {
    const source = readFileSync(bundle, 'utf8');
    const rules = bundle === 'dist/extension.js' ? [...FORBIDDEN_ALL, ...FORBIDDEN_SHELL_SYNC] : FORBIDDEN_ALL;
    for (const [needle, why] of rules) {
        if (source.includes(needle)) {
            console.error(`${bundle}: contains ${needle} (${why})`);
            failures++;
        }
    }
}
if (failures) process.exit(1);
console.log('bundles: UI only (no HTTP client, no file writes, no Shell sync I/O, no prod dev hooks)');
