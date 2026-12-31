export interface StoreHistory {
  store_id: number;
  store_name: string;
  brand: string;
  batch_id: string;
  attempt_id: string;
  counts: Record<string, number>;
  updated_at: string;
}
export type EvidenceKind = 'persisted_readback' | 'editor_snapshot' | 'source_only';
export type Fields = Record<string, unknown>;
export interface ImageCollection {
  discovered_count?: number;
  state: string;
  message: string;
  images: string[];
  failures: { index: number; reason: string }[];
}
export interface FulfillmentPricing {
  keepa?: {
    updated_at: string;
    review_reason?: string;
    tokens_consumed?: number | null;
    tokens_left?: number | null;
    cache_hit?: boolean;
  };
  fba_price?: number | null;
  fba_shipping?: number | null;
  web_adjustment?: number | null;
  fbm_price?: number | null;
  fbm_shipping?: number | null;
  selected_price?: number | null;
  price_source?: 'FBM' | 'FBA' | 'WEB' | 'KEEPA_NEW' | 'NONE';
  price_reason?: string;
}
export interface SourceCapture extends FulfillmentPricing {
  stock?: string;
  stock_state?: 'in' | 'low' | 'out' | 'unknown';
  availability?: string;
  wraith_test?: {
    status?: string;
    location_verified?: boolean;
    attempts: number;
    message: string;
    challenge_seen: boolean;
    challenge_cleared: boolean;
  } | null;
  method?: string;
  image_collection?: ImageCollection;
  status: 'captured' | 'partial' | 'verification_required' | 'browser_required';
  asin: string;
  source_url: string;
  captured_at?: string;
  capture_id?: string;
  variant_sku?: string;
  seller?: string | null;
  price?: string | null;
  original_price_state?: 'verified' | 'ambiguous' | 'not_displayed';
  original_price?: string | null;
  basis_price?: string | null;
  currency?: string | null;
  shipping?: string | null;
  delivery?: string | null;
  delivery_location?: string | null;
  offer_scope?: string;
  offers_need_browser?: boolean;
  sync?: { filled: string[]; preserved: string[] };
  issues?: string[];
}
export interface ProductCopy {
  title: string;
  description: string;
  features: string[];
}
export interface EvidenceStatus {
  manual_review?: {
    complete: boolean;
    valid: boolean;
    at: string;
    actor: string;
    note: string;
  } | null;
  evidence_kind: EvidenceKind;
  fill_complete: boolean;
  save_succeeded: boolean;
  readback_verified: boolean;
  local_edit?: {
    revision: string;
    changed: boolean;
    updated_at: string;
    source_changed: boolean;
    conflicts: string[];
    changes: { field: string; variant_sku: string; key: string; value: unknown }[];
  };
}
export interface Variant {
  purchase_price?: string | null;
  seller_origin?: 'parent' | 'direct';
  sku: string;
  asin: string;
  source_url: string;
  seller: string;
  attributes: Fields;
  images: string[];
  price: string | null;
  stock: string | null;
  ean: string;
  product_id_type: string;
  swatch_attribute: string;
  swatch_image: string;
  shipping_weight: string;
  copy: ProductCopy;
  source_facts: Fields;
  price_check: Fields;
  stock_check: Fields;
  raw_cells: Fields;
  identity_note: string;
}
export interface GigaSummary {
  estimated_totals: string[];
  unit_price: string | null;
  shipping_fee: string | null;
  currency: string;
  price_note: string;
  inventory: number | null;
  giga_index: string | null;
  low_score_threshold: number;
  seller: Fields;
  product_return_rate?: unknown;
  risks: string[];
}
export interface SaleyeeSummary {
  inventory: number | null;
  shipping: string | null;
  landed: string | null;
  warnings: string[];
}
export interface ProductSummary extends EvidenceStatus {
  variant_search?: {
    matches: Record<string, string[]>;
    preview: Pick<Variant, 'sku' | 'asin' | 'attributes' | 'images' | 'price' | 'stock' | 'purchase_price'>[];
  };
  matching_variant_skus?: string[];
  saleyee_summary?: SaleyeeSummary | null;
  store_history?: StoreHistory[];
  giga_summary?: GigaSummary | null;
  listing_count: number;
  ranked_store_count?: number;
  listing_stores: { store: string; count: number }[];
  seller_blacklist: SellerBlock[];
  category: string;
  id: string;
  asin: string;
  sku: string;
  source: string;
  source_url: string;
  seller: string;
  store: string;
  brand: string;
  template: string;
  creator: string;
  uploaded_at: string;
  observed_at: string;
  title: string;
  image: string;
  image_fallbacks?: string[];
  variant_count: number;
  prices: (string | null)[];
  purchase_prices?: string[];
  currency?: string;
  issue_count: number;
  import_history?: { importer: string; imported_at: string }[];
}
export interface ProductDetail extends EvidenceStatus {
  purchase_price?: string | null;
  catalog_visible?: boolean;
  store_history?: StoreHistory[];
  giga_summary?: GigaSummary | null;
  seller_blacklist: SellerBlock[];
  category: string;
  id: string;
  external_id: string;
  asin: string;
  sku: string;
  platform_sku: string;
  source: string;
  source_url: string;
  seller: string;
  store: string;
  brand: string;
  template: string;
  record_id: string;
  creator: string;
  uploaded_at: string;
  observed_at: string;
  multiplier: string;
  copy: ProductCopy;
  images: string[];
  price: string | null;
  stock: string | null;
  msrp: string | null;
  ean: string;
  fields: Fields;
  management: Fields[];
  variants: Variant[];
  source_facts: Fields;
  issues: Fields[];
  resolved_issues?: Fields[];
  checks: Fields;
  evidence: Fields;
  history: { id: number; observed_at: string; evidence_kind: EvidenceKind; digest: string }[];
}
export interface Stats {
  unique_counts: { all_products: number; complete: number; review: number };
  listings: number;
  products: number;
  variants: number;
  saved: number;
  complete: number;
  verified: number;
  reopened: number;
  review: number;
  stores: { store: string; count: number }[];
  brands: string[];
  dates: string[];
  categories: { value: string; label: string; count: number }[];
  shipping_addresses?: { value: string; label: string; count: number }[];
  return_addresses?: { value: string; label: string; count: number }[];
}
export interface ProductPage {
  items: ProductSummary[];
  total: number;
  page: number;
  page_size: number;
}
export interface ImportResult {
  created: number;
  updated: number;
  unchanged: number;
  older_skipped: number;
  snapshots_added: number;
}
export interface ImportRecord {
  id: number;
  at: string;
  namespace: string;
  label: string;
  result: ImportResult;
  kind: 'folder' | 'files' | 'legacy';
  file_count: number;
  started_at: string;
  files: {
    id: number;
    at: string;
    label: string;
    namespace: string;
    path: string;
    result: ImportResult;
  }[];
}

export interface ImportContext {
  batch_id: string;
  file_id: string;
  name: string;
  kind: 'folder' | 'files';
  path: string;
}

export interface SellerBlock {
  id: number;
  source: string;
  seller: string;
  reason: string;
  active: number;
  created_at: string;
  updated_at: string;
}
export interface SellerBlockPage {
  items: SellerBlock[];
  total: number;
  page: number;
  page_size: number;
}

export interface ListingStore {
  marketplace?: 'US' | 'CA';
  currency?: 'USD' | 'CAD';
  default_brand?: string;
  id: number;
  name: string;
  marketplace_name: string;
  active: number;
  origin: string;
  sku_code: string | null;
}
export interface PrelistingSelectionItem {
  currency?: string;
  listing_id: string;
  title: string;
  source: string;
  asin: string;
  image: string;
  variants: {
    sku: string;
    asin: string;
    image: string;
    price: string | null;
    stock: string | null;
    attributes: Fields;
  }[];
}
export interface PrelistingSelection {
  variant_filters?: Record<string, string>;
  listing_ids?: string[];
  variant_skus?: Record<string, string[]>;
  filters?: Record<string, string>;
}
export interface PlanInput extends PrelistingSelection {
  store_id: number;
  brand: string;
  multiplier: string;
  template_batches?: Record<string, string>;
}
export interface ReusableTemplate {
  batch_id: string;
  revision: number;
  version: string;
  store_name: string;
  brand: string;
  multiplier: string;
  updated_at: string;
  sku_count: number;
  title: string;
  digest: string;
}
export interface TemplateOptions {
  items: { listing_id: string; title: string; options: ReusableTemplate[] }[];
}
export interface PricePlan extends FulfillmentPricing {
  stock_state?: SourceCapture['stock_state'];
  availability?: string;
  legacy_offer?: boolean;
  price_basis?: string;
  capture_required?: boolean;
  capture_sku?: string;
  source_stock?: number | null;
  unit_price?: string | null;
  shipping_fee?: string | null;
  currency?: string;
  sku: string;
  platform_sku?: string | null;
  assigned_identifier?: {
    state: 'pending' | 'assigned' | 'exhausted';
    type: string;
    value: string;
  };
  asin: string;
  current_price: string | null;
  source_price?: string | null;
  stock: string | null;
  base: string | null;
  landed: string | null;
  original: string | null;
  price: string | null;
  error: string;
  content?: Pick<
    Variant,
    | 'images'
    | 'attributes'
    | 'product_id_type'
    | 'ean'
    | 'swatch_attribute'
    | 'swatch_image'
    | 'shipping_weight'
    | 'copy'
    | 'source_url'
    | 'seller'
  >;
}
export interface PreviewBaseline {
  items: Record<string, string>;
  context: string;
}
export interface PrelistingChanges {
  changed_listing_ids: string[];
  removed_listing_ids: string[];
  context_changed: boolean;
  details_available: boolean;
}
export interface PrelistingPreview {
  preview_baseline?: PreviewBaseline;
  creation_changes?: PrelistingChanges;
  sku_rule?: string;
  store: ListingStore;
  brand: string;
  multiplier: string;
  total: number;
  variant_count: number;
  ready_count: number;
  can_create: boolean;
  preview_hash: string;
  execution_enabled: boolean;
  items: {
    category?: string;
    category_hints?: string[];
    source?: string;
    listing_id: string;
    creation_changed?: boolean;
    asin: string;
    sku: string;
    title: string;
    source_store: string;
    template: string;
    reuse_template?: ReusableTemplate;
    store_history?: StoreHistory[];
    observed_at: string;
    status: 'ready' | 'review';
    errors: string[];
    warnings: string[];
    msrp: string | null;
    variants: PricePlan[];
  }[];
}
export interface PrelistingBatch {
  deleted_at?: string | null;
  id: string;
  status: 'draft' | 'confirmed' | 'cancelled';
  created_at: string;
  updated_at: string;
  preview: PrelistingPreview;
  execution_enabled: boolean;
}
export interface BatchPage {
  items: {
    deleted_at?: string | null;
    id: string;
    status: PrelistingBatch['status'];
    review_failed_count: number;
    processing_count?: number;
    awaiting_publication_count?: number;
    unknown_count?: number;
    published_count?: number;
    unsubmitted_count: number;
    created_at: string;
    store: string;
    brand: string;
    multiplier: string;
    total: number;
    ready_count: number;
    variant_count: number;
  }[];
  total: number;
  page: number;
  page_size: number;
}

export interface AccountActivityRow {
  date: string;
  actor_id: number;
  username: string;
  collected_spu: number;
  collected_sku: number;
  uploaded_spu: number;
  uploaded_sku: number;
  upload_success_spu: number;
  upload_success_sku: number;
  upload_failed_spu: number;
  upload_failed_sku: number;
  upload_processing_spu: number;
  upload_processing_sku: number;
}

export interface AccountActivityAccount extends Omit<AccountActivityRow, 'date'> {
  id: number;
  active: boolean;
}

export interface AccountActivityStats {
  start_date: string;
  end_date: string;
  accounts: AccountActivityAccount[];
  account_options: Pick<AccountActivityAccount, 'id' | 'username' | 'active'>[];
  daily: AccountActivityRow[];
  totals: Omit<AccountActivityRow, 'date' | 'actor_id' | 'username'> & {
    collected: number;
    uploaded: number;
    upload_success: number;
    upload_failed: number;
    upload_processing: number;
  };
}
