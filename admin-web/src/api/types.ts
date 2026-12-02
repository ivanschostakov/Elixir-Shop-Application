export type Locale = "ru" | "en"

export type AdminPrincipal = {
  user: {
    id: number
    email: string | null
    name: string
    surname: string
    locale: Locale
  }
  roles: string[]
  permissions: string[]
}

export type AdminAuthResponse = {
  access_token: string
  token_type: "bearer"
  expires_in: number
  principal: AdminPrincipal
}

export type AdminChallenge = {
  status: "mfa_required" | "mfa_setup_required"
  challenge_token: string
  expires_in: number
}

export type Page<T> = {
  items: T[]
  total: number
  limit: number
  offset: number
}

export type Dashboard = {
  metrics: {
    revenue: string
    paid_orders: number
    average_order_value: string
    new_customers: number
    online_customers: number
    online_window_minutes: number
    failed_payments: number
    pending_reviews: number
    low_stock_variants: number
    abandoned_baskets: number
    integration_errors: number
    overdue_tasks: number
    sla_breached_tasks: number
    sla_compliance_percent: string
  }
  revenue_trend: Array<{ day: string; revenue: string; orders: number }>
}

export type AnalyticsSnapshot = {
  days: number
  generated_at: string
  sales: {
    summary: {
      revenue: string
      paid_orders: number
      units_sold: number
      average_order_value: string
      customers: number
      repeat_customers: number
      repeat_rate: string
    }
    trend: Array<{ date: string; revenue: string; orders: number }>
    payment_statuses: Array<{ status: string; count: number }>
  }
  customers: {
    summary: {
      total_customers: number
      new_customers: number
      active_customers: number
      inactive_customers: number
      abandoned_carts: number
      activation_rate: string
    }
    top_customers: Array<{ user_id: number; name: string; email: string | null; orders: number; ltv: string }>
    segments: Array<{ name: string; count: number }>
    devices: {
      platforms: Array<{ platform: string; customers: number }>
      app_versions: Array<{ platform: string; app_version: string; customers: number }>
      push_permissions: Array<{ permission: string; customers: number }>
    }
    events: Array<{ event_name: string; events: number; customers: number }>
    auth_daily: Array<{ date: string; registrations: number | null; logins: number | null }>
    app_opens: {
      total: number
      unique_customers: number
      average_per_customer: string
      daily: Array<{ period: string; opens: number; customers: number }>
      monthly: Array<{ period: string; opens: number; customers: number }>
    }
  }
  products: {
    summary: {
      active_products: number
      in_stock_products: number
      stock_coverage_rate: string
      low_stock_products: number
    }
    top_products: Array<{
      product_id: number
      name: string
      sku: string
      quantity: number
      revenue: string
      orders: number
      customers: number
      views: number
      viewers: number
      conversion_rate: string
      stock: number
    }>
    low_stock: Array<{ product_id: number; name: string; sku: string; stock: number }>
  }
  discounts: {
    summary: {
      total_discount: string
      applications: number
      referral_profiles: number
      active_referrals: number
      active_referral_rate: string
    }
    sources: Array<{ source: string; applications: number; discount_amount: string }>
  }
  marketing: {
    summary: {
      campaigns: number
      audience: number
      sent: number
      failed: number
      clicked: number
      delivery_rate: string
      click_rate: string
      failure_rate: string
    }
    campaigns: Array<{ campaign_id: number; name: string; status: string; goal: string | null; audience: number; sent: number; failed: number; clicked: number; delivery_rate: string; click_rate: string; created_at: string }>
  }
}

export type OrderStatusCode =
  | "processing"
  | "checkout_failed"
  | "created"
  | "invoice_sent"
  | "paid"
  | "waiting_response"
  | "packaged"
  | "sent"
  | "delivered"
  | "canceled"
  | "completed"
  | "refund_declined"

export type CustomerCompact = {
  id: number
  username: string | null
  name: string
  surname: string
  email: string | null
  phone_number: string | null
}

export type OrderListItem = {
  id: number
  order_code: string
  moysklad_customerorder_number?: string | null
  status: string
  status_code: OrderStatusCode
  customer: CustomerCompact
  items_count: number
  total_quantity: number
  grand_total: string
  currency: string
  payment_method: string | null
  manager_handoff_reason?: string | null
  payment_status: string
  delivery_service: string
  is_paid: boolean
  is_canceled: boolean
  amocrm_lead_id: number | null
  created_at: string
  updated_at: string
}

export type OrderDetail = OrderListItem & {
  basket_subtotal: string
  delivery_total: string
  comment: string | null
  delivery_string: string | null
  delivery_period_min: number | null
  delivery_period_max: number | null
  payment_provider: string | null
  payment_invoice_id: string | null
  payment_paid_at: string | null
  payment_error: string | null
  delivery_created_at: string | null
  delivery_provider_ref: string | null
  yandex_request_id: string | null
  moysklad_customerorder_id: string | null
  moysklad_invoiceout_id: string | null
  integration_links?: {
    amocrm: string | null
    moysklad: string | null
    delivery: string | null
  }
  recipient: Record<string, unknown>
  address: Record<string, unknown>
  items: Array<{
    id: number
    product_id: number
    variant_id: number
    product_name: string
    product_sku: string
    variant_name: string
    variant_sku: string | null
    quantity: number
    unit_price: string
    line_total: string
  }>
  benefits: Record<string, unknown>
  pricing_breakdown?: {
    discounts: Array<{ source_kind: string; amount: string; code: string | null; discount_percent: string | null }>
    balance: { status: "pending" | "confirmed" | "released"; before_balance: string | null; amount: string | null } | null
    agreed_amount_due?: string | null
  }
}

export type CustomerListItem = CustomerCompact & {
  is_active: boolean
  is_verified: boolean
  telegram_username: string | null
  orders_count: number
  paid_total: string
  last_order_at: string | null
  last_active_at: string | null
  created_at: string
  updated_at: string
}

export type CustomerMoySkladFinance = {
  counterparty_url: string | null
  account: {
    status: "fresh" | "stale" | "unavailable" | "unlinked"
    balance_rubles: string | null
    total_purchases_rubles: string | null
    loyalty_program: 0 | 1 | 2 | null
    personal_discount_percent: string | null
    own_promo_code: string | null
    referrer_promo_code: string | null
    fetched_at: string | null
    issue: string | null
  }
}

export type CustomerAmoCRMFinance = {
  status: "fresh" | "unavailable" | "unlinked"
  contact_url: string | null
  updated_at: string | null
  balance: string | null
  sales_total: string | null
  bonus_points: string | null
  loyalty_program: string | null
  own_promo_code: string | null
  referrer_promo_code: string | null
}

export type CustomerDetail = CustomerListItem & {
  contact_id: number | null
  moysklad_counterparty_id: string | null
  promo_code: string | null
  basket_items: number
  basket_total: string
  favourites_count: number
  push_tokens_count: number
  push_delivery_status: "ready" | "no_token" | "permission_denied" | "unknown"
  push_reachable: boolean
  last_push_token_at: string | null
  last_push_dispatch_at: string | null
  referral_discount_base_total: string
  referral_discount_percent: string
  total_product_views: number
  total_cart_quantity: number
  marketing_profile: {
    lifecycle_stage: string
    lead_score: number
    engagement_score: number
    first_seen_at: string | null
    last_seen_at: string | null
    last_event_name: string | null
    last_platform: string | null
    last_app_version: string | null
    push_permission: string
    preferred_language: string | null
    timezone: string | null
    sessions_count: number
    total_events: number
    product_views: number
    category_views: number
    searches_count: number
    banner_clicks: number
    push_opens: number
    push_clicks: number
    cart_adds: number
    cart_removes: number
    checkout_started: number
    checkout_failed: number
    orders_created: number
    orders_paid: number
    last_purchase_at: string | null
    updated_at: string
  } | null
  devices: Array<{
    id: number
    installation_id: string
    platform: string
    app_version: string | null
    app_build: string | null
    os_version: string | null
    device_model: string | null
    language: string | null
    timezone: string | null
    push_permission: string
    install_source: string | null
    first_seen_at: string
    last_seen_at: string
    sessions_count: number
    is_active: boolean
  }>
  recent_events: Array<{
    id: number
    event_id: string
    event_name: string
    source: string
    session_id: string | null
    device_id: number | null
    entity_type: string | null
    entity_id: number | null
    occurred_at: string
    received_at: string
    properties: Record<string, unknown>
    attribution: Record<string, unknown>
  }>
  consents: Array<{
    id: number
    purpose: string
    channel: string
    is_granted: boolean
    source: string
    policy_version: string | null
    granted_at: string | null
    revoked_at: string | null
    last_changed_at: string
  }>
  attribution: {
    first_source: string | null
    first_medium: string | null
    first_campaign: string | null
    first_content: string | null
    first_term: string | null
    first_referrer: string | null
    first_landing_page: string | null
    first_touch_at: string | null
    last_source: string | null
    last_medium: string | null
    last_campaign: string | null
    last_content: string | null
    last_term: string | null
    last_referrer: string | null
    last_landing_page: string | null
    last_touch_at: string | null
    install_source: string | null
  } | null
  notes: Array<{ id: number; body: string; author_name: string; created_at: string; updated_at: string }>
}

export type Product = {
  id: number
  system_id: string
  sku: string
  name: string
  description: string | null
  usage: string | null
  expiration: string | null
  in_stock: boolean
  archived: boolean
  is_visible_in_app: boolean
  priority: number
  is_new_manual: boolean
  is_new: boolean
  discount_percent: string
  effective_discount_percent: string
  stock_reduction_override: number | null
  effective_stock_reduction: number
  image_url: string
  category_ids: number[]
  variants: Array<{
    id: number
    system_id: string
    sku: string | null
    name: string
    stock: number
    display_stock: number
    price: string
    archived: boolean
    image_url: string
  }>
  created_at: string
  updated_at: string
}

export type CatalogStockSettings = {
  enabled: boolean
  reduction: number
  updated_at: string | null
}

export type Category = {
  id: number
  name: string
  description: string | null
  archived: boolean
  is_visible_in_app: boolean
  app_display_order: number
  discount_percent: string
  created_at: string
  updated_at: string
}

export type Review = {
  id: number
  product_id: number
  product_name: string
  user_id: number | null
  author_name: string
  author_email: string | null
  hide_sender_name: boolean
  value: number
  text: string | null
  answer: string | null
  status: "pending" | "published" | "rejected"
  attachments: string[]
  attachment_items: Array<{
    id: number
    url: string
    mime_type: string | null
    moderation_status: "approved" | "rejected" | "pending"
    created_at: string
  }>
  spam_score: number
  profanity_flag: boolean
  duplicate_flag: boolean
  suspicious_ip_flag: boolean
  moderation_flags: Record<string, unknown>
  internal_moderation_comment: string | null
  submitter_ip: string | null
  appeal_status: string
  moderated_at: string | null
  restored_at: string | null
  customer_notified_at: string | null
  created_at: string
  updated_at: string
}

export type ProductQuestion = {
  id: number
  product_id: number
  product_name: string
  user_id: number | null
  author_name: string
  author_email: string | null
  text: string
  answer: string | null
  status: "pending" | "published" | "rejected"
  internal_moderation_comment: string | null
  moderated_at: string | null
  created_at: string
  updated_at: string
}

export type ReviewModerationEvent = {
  id: number
  action: string
  actor_name: string | null
  comment: string | null
  before_json: Record<string, unknown> | null
  after_json: Record<string, unknown> | null
  metadata_json: Record<string, unknown>
  created_at: string
}

export type Banner = {
  id: number
  image_path: string
  desktop_image_path: string | null
  mobile_image_path: string | null
  title: string | null
  inner_link: string | null
  outer_link: string | null
  priority: number
  archived: boolean
  status: "draft" | "scheduled" | "published" | "archived"
  starts_at: string | null
  ends_at: string | null
  audience_json: Record<string, unknown>
  click_count: number
  impression_count: number
  created_at: string
  updated_at: string
}

export type BannerUpload = {
  image_path: string
  url: string
}

export type BannerStats = {
  banner_id: number
  impressions: number
  clicks: number
  ctr_percent: string
  daily: Array<{
    day: string
    impressions: number
    clicks: number
    ctr_percent: string
  }>
}

export type BusinessContent = {
  id: number
  code: string
  title_ru: string
  title_en: string
  body_ru: string
  body_en: string
  link_url: string | null
  status: "draft" | "published" | "archived"
  metadata_json: Record<string, unknown>
  version: number
  updated_by_name: string | null
  created_at: string
  updated_at: string
}

export type BusinessContentVersion = {
  id: number
  version: number
  actor_name: string | null
  snapshot_json: Record<string, unknown>
  created_at: string
}

export type IntegrationStatus = {
  provider: string
  label: string
  configured: boolean
  status: "healthy" | "warning" | "error" | "disabled"
  last_run_at: string | null
  last_run_status: string | null
  last_error: string | null
}

export type IntegrationRun = {
  id: number
  provider: string
  operation: string
  status: string
  target_type: string | null
  target_id: string | null
  retry_of_id: number | null
  attempts: number
  max_attempts: number
  counters_json: Record<string, unknown>
  error: string | null
  started_at: string
  heartbeat_at: string | null
  next_attempt_at: string | null
  finished_at: string | null
}

export type IntegrationQueueHealth = {
  queue_available: boolean
  queue_depth: number
  processing_depth: number
  scheduled_depth: number
  queued: number
  running: number
  retrying: number
  failed_24h: number
  stale_running: number
  oldest_pending_at: string | null
}

export type ReadinessCheck = {
  key: string
  label_ru: string
  label_en: string
  status: "ok" | "warning" | "error" | "unknown"
  message_ru: string
  message_en: string
  details: Record<string, unknown>
}

export type WorkerHeartbeat = {
  name: string
  status: "ok" | "warning" | "unknown"
  last_seen_at: string | null
  stale_after_seconds: number
}

export type ProductionReadiness = {
  overall_status: "ok" | "warning" | "error" | "unknown"
  generated_at: string
  public_host: string | null
  checklist_summary: Record<"ok" | "warning" | "error" | "unknown", number>
  checks: ReadinessCheck[]
  workers: WorkerHeartbeat[]
}

export type SavedView = {
  id: number
  owner_user_id: number
  resource: string
  name: string
  state_json: Record<string, unknown>
  is_shared: boolean
  created_at: string
  updated_at: string
}

export type AdminExport = {
  id: number
  resource: string
  format: "csv" | "xlsx"
  status: string
  rows: number | null
  file_name: string | null
  error: string | null
  started_at: string
  finished_at: string | null
}

export type Role = {
  id: number
  code: string
  name_ru: string
  name_en: string
  permissions: string[]
  description_ru: string
  description_en: string
}

export type Staff = {
  user_id: number
  email: string | null
  name: string
  surname: string
  is_active: boolean
  mfa_enabled: boolean
  last_login_at: string | null
  role_codes: string[]
}

export type AdminInvitation = {
  id: number
  email: string
  role_codes: string[]
  role_names_ru: string[]
  role_names_en: string[]
  invited_by_name: string
  status: "pending" | "accepted" | "expired" | "revoked"
  created_at: string
  expires_at: string
  accepted_at: string | null
  revoked_at: string | null
  last_sent_at: string
  send_count: number
}

export type AdminInvitationPreview = {
  email: string
  role_codes: string[]
  role_names_ru: string[]
  role_names_en: string[]
  invited_by_name: string
  status: "pending" | "accepted" | "expired" | "revoked"
  expires_at: string
  existing_user: boolean
}

export type AuditLog = {
  id: number
  actor_name: string
  action: string
  entity_type: string
  entity_id: string | null
  before_json: Record<string, unknown> | null
  after_json: Record<string, unknown> | null
  context_json: Record<string, unknown>
  ip_address: string | null
  request_id: string | null
  created_at: string
}

export type SearchResult = {
  type: "order" | "customer" | "product"
  id: number
  title: string
  subtitle: string
  path: string
}

export type ReferralProfile = {
  id: number
  user_id: number
  reward_program: "combined"
  reward_program_selected_at: string | null
  reward_program_selection_source: string | null
  bitrix_user_id: number | null
  bitrix_sync_status: string
  bitrix_synced_at: string | null
  partner_unlocked_at: string | null
  partner_program_status: "locked" | "active"
  total_purchases: string
  referral_discount_base_total: string
  current_discount_percent: string
  created_at: string
  updated_at: string
}

export type ReferralSummary = {
  profiles_count: number
  active_referrers_count: number
  total_discount_base: string
  average_discount_percent: string
  max_discount_percent: string
  discount_bands: Array<{ band: string; count: number }>
  accruals_count: number
  pending_accrual_amount: string
  approved_accrual_amount: string
  rejected_accrual_amount: string
}

export type ReferralAccrual = {
  id: number
  purchase_id: number
  order_id: number
  external_order_id: string
  buyer_user_id: number | null
  beneficiary_user_id: number | null
  beneficiary_bitrix_user_id: number
  beneficiary_email: string | null
  beneficiary_name: string | null
  promo_code: string | null
  period: string
  level: 1 | 2
  buyer_discount_percent: string
  referrer_discount_percent: string
  commission_percent: string
  order_amount: string
  commission_amount: string
  currency: string
  status: "pending" | "approved" | "rejected"
  reason: string | null
  wallet_sync_status: "pending" | "waiting_for_wallet" | "credited" | "reversed" | "not_applicable" | "failed" | "reversal_failed"
  bonus_points_credited: number | null
  bonus_rubles_credited: string | null
  wallet_synced_at: string | null
  wallet_sync_error: string | null
  wallet_reversed_at: string | null
  bitrix_sync_status: "pending" | "synced" | "failed"
  paid_at: string
  created_at: string
  updated_at: string
}

export type CustomerSegment = {
  id: number
  owner_user_id: number
  owner_name: string
  name: string
  filters_json: SegmentDefinition
  is_shared: boolean
  segment_type: "dynamic" | "static"
  audience_count: number
  push_reachable_count: number
  snapshot_version: number
  snapshot_at: string | null
  snapshot_count: number
  created_at: string
  updated_at: string
}

export type SegmentCondition = {
  field: string
  operator: string
  value?: unknown
}

export type SegmentDefinition = {
  version: 2
  combinator: "and" | "or"
  conditions: Array<SegmentCondition | SegmentDefinition>
  exclusions: number[]
}

export type AudiencePreview = {
  count: number
  push_reachable_count: number
  sample: Array<{
    id: number
    name: string
    surname: string
    email: string | null
    phone_number: string | null
    orders_count: number
    paid_total: string
    last_order_at: string | null
  }>
}

export type SegmentHistory = {
  id: number
  action: string
  actor_name: string | null
  before_json: Record<string, unknown> | null
  after_json: Record<string, unknown> | null
  metadata_json: Record<string, unknown>
  created_at: string
}

export type AdminTask = {
  id: number
  title: string
  description: string | null
  status: "open" | "in_progress" | "done" | "canceled"
  priority: "low" | "normal" | "high" | "urgent"
  due_at: string | null
  completed_at: string | null
  sla_policy_id: number | null
  response_due_at: string | null
  resolution_due_at: string | null
  first_started_at: string | null
  sla_breached_at: string | null
  customer_user_id: number | null
  customer_name: string | null
  order_id: number | null
  order_code: string | null
  assignee_user_id: number
  assignee_name: string
  created_by_name: string | null
  created_at: string
  updated_at: string
}

export type AssigneeOption = { user_id: number; name: string }

export type PushCampaign = {
  id: number
  name: string
  title: string
  body: string
  deep_link: string | null
  template_id: number | null
  template_name: string | null
  goal: string | null
  utm_json: Record<string, string>
  status: "draft" | "scheduled" | "queued" | "running" | "completed" | "failed" | "canceled"
  segment_id: number | null
  segment_name: string | null
  audience_count: number
  sent_count: number
  skipped_count: number
  failed_count: number
  opened_count: number
  clicked_count: number
  delivery_rate: string
  click_rate: string
  scheduled_at: string | null
  started_at: string | null
  finished_at: string | null
  error: string | null
  created_at: string
  updated_at: string
}

export type PushCampaignTemplate = {
  id: number
  code: string
  category: string
  name_ru: string
  name_en: string
  title_ru: string
  title_en: string
  body_ru: string
  body_en: string
  deep_link: string | null
  goal: string | null
  is_active: boolean
}

export type PushCampaignPreview = {
  title: string
  body: string
  deep_link: string | null
  segment_id: number
  segment_name: string
  audience_count: number
  push_reachable_count: number
  estimated_send_count: number
  warnings: string[]
}

export type PushCampaignRecipient = {
  id: number
  user_id: number
  customer_name: string
  customer_email: string | null
  status: string
  attempts: number
  error: string | null
  sent_at: string | null
  opened_at: string | null
  clicked_at: string | null
}

export type PushCampaignMetrics = {
  campaign_id: number
  audience_count: number
  sent_count: number
  skipped_count: number
  failed_count: number
  opened_count: number
  clicked_count: number
  pending_count: number
  delivery_rate: string
  click_rate: string
  failure_rate: string
}

export type MarketingAutomation = {
  id: number
  code: string
  name_ru: string
  name_en: string
  is_enabled: boolean
  settings_json: Record<string, unknown>
  last_run_at: string | null
  last_result_json: Record<string, unknown>
  last_error: string | null
  updated_at: string
}

export type OrderAutomationRule = {
  id: number
  name: string
  description: string | null
  is_enabled: boolean
  priority: number
  conditions_json: {
    status_codes?: OrderStatusCode[]
    payment_statuses?: string[]
    min_age_minutes?: number
    missing_delivery?: boolean
    missing_moysklad?: boolean
    only_active?: boolean
  }
  action_json: Record<string, unknown> & { kind?: "create_task" | "queue_operation" | "push_customer" }
  created_by_name: string | null
  last_run_at: string | null
  last_match_count: number
  last_error: string | null
  executions_count: number
  created_at: string
  updated_at: string
}

export type OrderAutomationExecution = {
  id: number
  rule_id: number
  order_id: number
  order_code: string
  action_kind: string
  status: string
  result_json: Record<string, unknown>
  error: string | null
  executed_at: string
}

export type OrderAutomationPreview = {
  matched: number
  sample: Array<{
    order_id: number
    order_code: string
    status_code: OrderStatusCode
    payment_status: string
    customer_name: string
    created_at: string
  }>
}

export type OrderAutomationPreset = {
  code: string
  name_ru: string
  name_en: string
  description_ru: string
  description_en: string
  priority: number
  conditions_json: OrderAutomationRule["conditions_json"]
  action_json: Record<string, unknown>
  exists: boolean
  rule_id: number | null
}

export type OrderAutomationPresetApplyResponse = {
  created: number
  skipped: number
  items: OrderAutomationPreset[]
}

export type SlaPolicy = {
  id: number
  priority: "low" | "normal" | "high" | "urgent"
  name_ru: string
  name_en: string
  response_minutes: number
  resolution_minutes: number
  is_enabled: boolean
  updated_at: string
}

export type SlaSummary = {
  assignee_user_id: number
  assignee_name: string
  open_tasks: number
  breached_tasks: number
  completed_30d: number
  on_time_30d: number
  compliance_percent: string
}

export type AdminAlert = {
  id: number
  severity: "info" | "warning" | "error"
  source: string
  code: string
  title_ru: string
  title_en: string
  message: string
  entity_type: string | null
  entity_id: string | null
  path: string | null
  occurrence_count: number
  is_read: boolean
  last_occurred_at: string
  resolved_at: string | null
  created_at: string
}

export type AlertPage = {
  items: AdminAlert[]
  unread_count: number
  total: number
}

export type DashboardPreference = {
  widgets: string[]
  updated_at: string | null
}

export type SupportConversationStatus = "new" | "open" | "waiting_customer" | "waiting_team" | "resolved" | "spam"
export type CrmPriority = "low" | "normal" | "high" | "urgent"

export type SupportAttachment = {
  id: number
  original_filename: string
  mime_type: string
  size_bytes: number
  download_url: string
}

export type SupportMessage = {
  id: number
  sender_type: "user" | "admin" | "system"
  body: string
  author_user_id: number | null
  author_name: string
  author_role: string | null
  is_internal: boolean
  delivered_at: string | null
  read_at: string | null
  attachments: SupportAttachment[]
  created_at: string
  updated_at: string
}

export type SupportConversation = {
  id: number
  customer_user_id: number
  customer_name: string
  customer_email: string | null
  customer_phone: string | null
  subject: string | null
  status: SupportConversationStatus
  priority: CrmPriority
  assignee_user_id: number | null
  assignee_name: string | null
  order_id: number | null
  order_code: string | null
  response_due_at: string | null
  resolution_due_at: string | null
  first_responded_at: string | null
  resolved_at: string | null
  last_message_at: string | null
  sla_breached_at: string | null
  admin_unread_count: number
  customer_unread_count: number
  last_message_preview: string | null
  created_at: string
  updated_at: string
}

export type SupportConversationDetail = SupportConversation & {
  messages: SupportMessage[]
}

export type SupportCustomer = {
  id: number
  name: string
  surname: string
  email: string | null
  phone_number: string | null
  is_active: boolean
  active_conversation_id: number | null
}

export type AIChatListItem = {
  id: number
  user_id: number
  customer_name: string
  customer_email: string | null
  messages_count: number
  user_messages_count: number
  total_tokens: number
  last_message: string | null
  last_activity_at: string
  created_at: string
}

export type AIChatMessage = {
  id: number
  sender: "user" | "ai" | string
  text: string
  context: Record<string, unknown>
  attachments: Array<{
    id: number
    name: string
    mime_type: string | null
    size_bytes: number
    url: string
  }>
  usage: {
    input_tokens: number
    cached_input_tokens: number
    output_tokens: number
    bot_model: string
    openai_model: string
  } | null
  created_at: string
}

export type AIChatAction = {
  id: number
  event_name: "ai_chat_message_sent" | "ai_recommendation_shown" | "ai_action_clicked" | "ai_action_completed" | string
  source: string
  message_id: number | null
  action_id: string | null
  action_type: string | null
  product_id: number | null
  variant_id: number | null
  basket_item_id: number | null
  properties: Record<string, unknown>
  occurred_at: string
}

export type AIChatDetail = {
  id: number
  user_id: number
  customer_name: string
  customer_email: string | null
  customer_phone: string | null
  conversation_id: string
  current_tokens: number
  total_tokens: number
  messages: AIChatMessage[]
  actions: AIChatAction[]
  created_at: string
  updated_at: string
}

export type AIChatSecuritySource = "app" | "bitrix"

export type AIChatSecuritySourceSummary = {
  source: AIChatSecuritySource
  configured: boolean
  window_hours: number
  events: number
  messages: number
  suspicious: number
  active_bans: number
  error: string | null
}

export type AIChatSecurityOverview = {
  app: AIChatSecuritySourceSummary
  bitrix: AIChatSecuritySourceSummary
}

export type AIChatSecurityEvent = {
  id: number
  source: AIChatSecuritySource
  event_type: string
  outcome: string
  account_id: string
  email_address: string | null
  display_name: string | null
  ip_address: string | null
  session_id: number | null
  message_id: number | null
  risk_score: number
  is_suspicious: boolean
  risk_reasons: string[]
  details: Record<string, unknown>
  created_at: string
}

export type AIChatBan = {
  id: number
  source: AIChatSecuritySource
  ban_type: "account" | "ip"
  subject: string
  reason: string
  is_active: boolean
  created_by: string | null
  expires_at: string | null
  revoked_at: string | null
  revoked_by: string | null
  created_at: string
  updated_at: string
}

export type LeadStatus = "new" | "contacted" | "interested" | "waiting" | "converted" | "lost"

export type CrmLead = {
  id: number
  title: string
  source: "manual" | "support" | "ai_chat" | "customer_intelligence" | string
  status: LeadStatus
  priority: CrmPriority
  score: number
  customer_user_id: number | null
  customer_name: string | null
  conversation_id: number | null
  product_id: number | null
  product_name: string | null
  category_id: number | null
  category_name: string | null
  owner_user_id: number | null
  owner_name: string | null
  converted_order_id: number | null
  converted_order_code: string | null
  contact_name: string | null
  contact_email: string | null
  contact_phone: string | null
  description: string | null
  next_action_at: string | null
  lost_reason: string | null
  converted_at: string | null
  lost_at: string | null
  created_at: string
  updated_at: string
}

export type CrmLeadDetail = CrmLead & {
  stage_history: Array<{
    id: number
    from_status: string | null
    to_status: string
    changed_by_name: string | null
    reason: string | null
    created_at: string
  }>
  notes: Array<{
    id: number
    body: string
    author_name: string | null
    created_at: string
    updated_at: string
  }>
}
