import { beforeEach, expect, it, vi } from 'vitest';
import { publishingApi, type GenerationJob } from '../api/publishing';
import { collectListingSources } from './sourceCollection';
import { collectAndResume } from './listingSourceSession';

vi.mock('../api/publishing', () => ({publishingApi: {sourceSession: vi.fn(), generation: vi.fn(), resumeSources: vi.fn()}}));
vi.mock('./sourceCollection', () => ({collectListingSources: vi.fn()}));

const old = {listing_id:'listing', asin:'B0H4GLVB5T', platform_sku:'old', sku:'2FT'};
const current = {listing_id:'listing', asin:'B0CDKN9FH1', platform_sku:'current', sku:'3FT'};
const job: GenerationJob = {id:'job', batch_id:'batch', state:'awaiting_sources', message:'', revision:1,
  report:{rows:{}, source_targets:[old, current]}};

beforeEach(() => vi.resetAllMocks());

it('reloads targets and receipts after a merge, then resumes within the same session', async () => {
  vi.mocked(publishingApi.sourceSession).mockResolvedValue({targets:[old, current], completed:{}});
  vi.mocked(collectListingSources).mockRejectedValueOnce(Object.assign(new Error(), {name:'SourcePlanChanged'}))
    .mockResolvedValueOnce({current:'receipt'});
  vi.mocked(publishingApi.generation).mockResolvedValue({job: {...job, report:{rows:{}, source_targets:[current],
    collected_sources:{current:'receipt'}}}, ai:{configured:true, model:'test', host:'test'}});
  await collectAndResume('batch', job, new AbortController().signal, vi.fn());
  expect(vi.mocked(collectListingSources).mock.calls[1][0]).toEqual([current]);
  expect(vi.mocked(collectListingSources).mock.calls[1][6]).toEqual({current:'receipt'});
  const token = vi.mocked(publishingApi.sourceSession).mock.calls[0][3];
  expect(publishingApi.resumeSources).toHaveBeenCalledWith('batch', 'job', {current:'receipt'}, token, {});
  expect(publishingApi.sourceSession).toHaveBeenCalledTimes(1);
});

it('keeps confirmed receipts and defers only outstanding targets when generating ready rows', async () => {
  vi.mocked(publishingApi.sourceSession).mockResolvedValue({targets:[old, current], completed:{current:'receipt'}});
  await collectAndResume('batch', job, new AbortController().signal, vi.fn(), false, undefined, true);
  expect(collectListingSources).not.toHaveBeenCalled();
  expect(publishingApi.resumeSources).toHaveBeenCalledWith('batch', 'job', {current:'receipt'},
    expect.any(String), {old:expect.stringContaining('暂缓补采')});
});


it('explicitly finishes old waiting jobs without scheduling AI from the editor', async () => {
  vi.mocked(publishingApi.sourceSession).mockResolvedValue({ targets: [current], completed: {} });
  vi.mocked(collectListingSources).mockResolvedValue({ current: 'receipt' });
  await collectAndResume('batch', job, new AbortController().signal, vi.fn(), false, undefined, false, true);
  expect(publishingApi.resumeSources).toHaveBeenCalledWith('batch', 'job', {current:'receipt'}, expect.any(String), {}, true);
});
