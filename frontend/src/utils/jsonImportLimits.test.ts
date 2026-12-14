import { describe, expect, it, vi } from 'vitest';
import { catalogApi } from '../api/client';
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
  it('accepts a real 80 MiB JSON file without multiplying its byte size', async () => {
    const raw = JSON.stringify({ schema_version: 1, namespace: 'test', label: 'test', listings: [{ sku: 'large' }] });
    const size = 80 * 1024 * 1024;
    const file = new File([raw, ' '.repeat(size - raw.length)], 'actual-80m.json');
    expect(file.size).toBe(size);
    const queue = useImportQueue();
    await queue.addFiles([{ file, path: file.name }]);
    expect(queue.pending.value).toHaveLength(1);
    expect(queue.entries.value[0]!.bytes).toBe(size);
    expect(queue.entries.value[0]!.message).toBe('');
    queue.clear();
  });
  it('limits each file to 100 MB without limiting the queue total', async () => {
    expect(MAX_IMPORT_BYTES).toBe(100 * 1024 * 1024);
    const queue = useImportQueue();
    await queue.addFiles([input(0, MAX_IMPORT_BYTES), input(1, MAX_IMPORT_BYTES), input(2, MAX_IMPORT_BYTES + 1)]);
    expect(queue.entries.value.map(entry => entry.state)).toEqual(['ready', 'ready', 'invalid']);
    expect(queue.entries.value[2]!.message).toContain('文件超过 100 MB');
    expect(queue.entries.value[2]!.message).toContain((MAX_IMPORT_BYTES + 1).toLocaleString());
  });
  it('accepts successive 76 MiB files before and after import and releases successful files', async () => {
    const queue = useImportQueue();
    const size = 76 * 1024 * 1024;
    const send = vi.spyOn(catalogApi, 'importJson').mockResolvedValue({ created: 1, updated: 0, unchanged: 0, older_skipped: 0, snapshots_added: 1 });
    try {
      await queue.addFiles([input(0, size)]);
      await queue.addFiles([input(1, size)]);
      expect(queue.pending.value).toHaveLength(2);
      expect(queue.entries.value.every(entry => !('raw' in entry))).toBe(true);
      await queue.ingest('');
      expect(send).toHaveBeenCalledTimes(2);
      expect(queue.finished.value.every(entry => !entry.file)).toBe(true);
      await queue.addFiles([input(2, size)]);
      expect(queue.pending.value).toHaveLength(1);
      expect(queue.pending.value[0]!.message).toBe('');
      await queue.addFiles([input(0, size)]);
      expect(queue.entries.value).toHaveLength(3);
      expect(queue.notice.value).toContain('1 个内容重复');
    } finally {
      send.mockRestore();
      queue.clear();
    }
  });
});
