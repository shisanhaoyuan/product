import { describe, expect, it } from 'vitest';
import { parseImport, droppedFiles, MAX_IMPORT_BYTES } from './importFiles';
import { useImportQueue } from '../composables/useImportQueue';

function input(index: number, size?: number) {
  const file = new File([JSON.stringify({ schema_version: 1, namespace: 'test', label: 'test', listings: [{ sku: String(index) }] })], `${index}.json`);
  if (size !== undefined) Object.defineProperty(file, 'size', { value: size });
  return { file, path: file.name };
}

describe('JSON import byte limits', () => {
  it('accepts 501 files and more than 5000 products per file', async () => {
    const queue = useImportQueue();
    await queue.addFiles(Array.from({ length: 501 }, (_, i) => input(i)));
    expect(queue.pending.value).toHaveLength(501);
    expect(parseImport(JSON.stringify({ schema_version: 1, namespace: 'test', label: 'test', listings: Array.from({ length: 5001 }, (_, i) => ({ sku: String(i) })) })).count).toBe(5001);
  });
  it('drains more than 500 JSON entries from a dropped directory', async () => {
    let read = false;
    const root = { name: 'folder', isDirectory: true, isFile: false, createReader: () => ({ readEntries: (done: (entries: unknown[]) => void) => {
      done(read ? [] : Array.from({ length: 501 }, (_, i) => ({ name: `${i}.json`, isFile: true, isDirectory: false, file: (callback: (file: File) => void) => callback(input(i).file) })));
      read = true;
    } }) };
    const files = await droppedFiles({ items: [{ kind: 'file', webkitGetAsEntry: () => root, getAsFile: () => null }], files: [] } as unknown as DataTransfer);
    expect(files).toHaveLength(501);
  });
  it('accepts exactly 100 MB but rejects larger files and cumulative queue overflow', async () => {
    expect(MAX_IMPORT_BYTES).toBe(100 * 1024 * 1024);
    const queue = useImportQueue();
    await queue.addFiles([input(0, MAX_IMPORT_BYTES), input(1, 1), input(2, MAX_IMPORT_BYTES + 1)]);
    expect(queue.entries.value.map(entry => entry.state)).toEqual(['ready', 'invalid', 'invalid']);
    expect(queue.entries.value[1]!.message).toContain('队列内容超过 100 MB');
    expect(queue.entries.value[2]!.message).toContain('文件超过 100 MB');
  });
});
