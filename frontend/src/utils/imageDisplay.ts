// Keep the editable source URL intact; only the display request uses our local cache.
export function imageDisplayCandidates(url: string, listingId?: string, thumbnail = false): string[] {
  if (thumbnail && /^\/api\/products\/images\/assets\/[a-f0-9]{64}$/.test(url)) {
    return [url + '?thumb=true', url];
  }
  if (
    listingId &&
    /^https:\/\/(?:(?:pg-cdn-a2|ps-cdn-s3)\.datacaciques\.com|(?:[a-z0-9-]+\.)*(?:media-amazon\.com|ssl-images-amazon\.com|gigab2b\.cn|gigab2b\.com|saleyee\.com|saleyee\.cn))\//i.test(
      url,
    )
  ) {
    const cached = `/api/products/${encodeURIComponent(listingId)}/images/cached?url=${encodeURIComponent(url)}`;
    return thumbnail ? [cached + '&thumb=true', cached, url] : [cached, url];
  }
  return [url];
}
