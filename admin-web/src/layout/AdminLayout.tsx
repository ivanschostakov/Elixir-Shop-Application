import {
  ApiOutlined,
  AppstoreOutlined,
  AuditOutlined,
  BarChartOutlined,
  BellOutlined,
  CommentOutlined,
  DashboardOutlined,
  GiftOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  ProductOutlined,
  SearchOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  ShoppingCartOutlined,
  TeamOutlined,
  ThunderboltOutlined,
  UserOutlined,
} from "@ant-design/icons"
import { useQuery } from "@tanstack/react-query"
import { AutoComplete, Avatar, Badge, Button, Divider, Drawer, Dropdown, Empty, Input, Layout, List, Menu, Segmented, Space, Tag, Typography } from "antd"
import { useMemo, useState } from "react"
import { Outlet, useLocation, useNavigate } from "react-router-dom"
import { apiRequest, queryString } from "../api/client"
import type { AlertPage, Dashboard, SearchResult } from "../api/types"
import { useAuth } from "../auth/AuthProvider"
import { domainLabel } from "../i18n/domain"
import { useLanguage } from "../i18n/LanguageProvider"

const { Header, Sider, Content } = Layout

export function AdminLayout() {
  const [collapsed, setCollapsed] = useState(false)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)
  const [search, setSearch] = useState("")
  const [notificationCenterOpen, setNotificationCenterOpen] = useState(false)
  const { principal, logout, hasPermission } = useAuth()
  const { locale, setLocale, t } = useLanguage()
  const navigate = useNavigate()
  const location = useLocation()
  const { data: searchResults } = useQuery({
    queryKey: ["global-search", search],
    queryFn: () => apiRequest<{ items: SearchResult[] }>(`/search${queryString({ q: search.trim() })}`),
    enabled: search.trim().length >= 2,
    staleTime: 15_000,
  })
  const { data: dashboard } = useQuery({
    queryKey: ["dashboard", "notification-center"],
    queryFn: () => apiRequest<Dashboard>("/dashboard"),
    enabled: hasPermission("dashboard.read"),
    refetchInterval: 60_000,
  })
  const alerts = useQuery({
    queryKey: ["admin-alerts", "header"],
    queryFn: () => apiRequest<AlertPage>("/alerts?limit=20"),
    enabled: hasPermission("alerts.read"),
    refetchInterval: 30_000,
  })

  const items = useMemo(() => {
    const allowed = (permission: string) => hasPermission(permission)
    return [
      allowed("dashboard.read") ? { key: "/", icon: <DashboardOutlined />, label: t("dashboard") } : null,
      allowed("orders.read") ? {
        key: "sales",
        icon: <ShoppingCartOutlined />,
        label: t("sales"),
        children: [
          { key: "/sales/orders", label: t("orders") },
          { key: "/sales/orders/reviews", label: locale === "ru" ? "Срочные сверки" : "Order reviews" },
        ],
      } : null,
      allowed("customers.read") || allowed("tasks.read") || allowed("leads.read") || allowed("support.read") || allowed("ai_chats.read") ? {
        key: "crm",
        icon: <TeamOutlined />,
        label: "CRM",
        children: [
          allowed("customers.read") ? { key: "/customers", label: t("customers") } : null,
          allowed("tasks.read") ? { key: "/tasks", label: t("tasks") } : null,
          allowed("leads.read") ? { key: "/leads", label: locale === "ru" ? "Лиды" : "Leads" } : null,
          allowed("support.read") || allowed("ai_chats.read") ? { key: "/communications", label: t("communications") } : null,
        ].filter(Boolean),
      } : null,
      allowed("catalog.read") ? {
        key: "catalog",
        icon: <ProductOutlined />,
        label: t("catalog"),
        children: [
          { key: "/catalog/products", label: t("products") },
          { key: "/catalog/categories", label: t("categories") },
        ],
      } : null,
      allowed("reviews.read") || allowed("banners.manage") ? {
        key: "content",
        icon: <CommentOutlined />,
        label: t("content"),
        children: [
          allowed("reviews.read") ? { key: "/content/reviews", label: t("reviews") } : null,
          allowed("reviews.read") ? { key: "/content/questions", label: locale === "ru" ? "Вопросы" : "Questions" } : null,
          allowed("banners.manage") ? { key: "/content/banners", label: t("banners") } : null,
          allowed("banners.manage") ? { key: "/content/business", label: t("businessContent") } : null,
        ].filter(Boolean),
      } : null,
      allowed("catalog.merchandise") || allowed("referrals.read") || allowed("segments.read") || allowed("campaigns.read") ? {
        key: "marketing", icon: <GiftOutlined />, label: t("marketing"), children: [
          allowed("referrals.read") || allowed("segments.read") || allowed("campaigns.read") ? { key: "/marketing", label: locale === "ru" ? "Кампании" : "Campaigns" } : null,
          allowed("catalog.merchandise") ? { key: "/marketing/promotions", label: locale === "ru" ? "Акции" : "Promotions" } : null,
        ].filter(Boolean),
      } : null,
      allowed("automation.read") || allowed("sla.read") || allowed("alerts.read") ? { key: "/automation", icon: <ThunderboltOutlined />, label: t("automation") } : null,
      allowed("analytics.read") ? { key: "/analytics", icon: <BarChartOutlined />, label: t("analytics") } : null,
      allowed("integrations.read") ? { key: "/integrations", icon: <ApiOutlined />, label: t("integrations") } : null,
      allowed("integrations.read") ? { key: "/readiness", icon: <SafetyCertificateOutlined />, label: t("readiness") } : null,
      allowed("staff.manage") || allowed("audit.read") ? {
        key: "settings",
        icon: <SettingOutlined />,
        label: t("settings"),
        children: [
          allowed("staff.manage") ? { key: "/settings/staff", icon: <UserOutlined />, label: t("staff") } : null,
          allowed("audit.read") ? { key: "/settings/audit", icon: <AuditOutlined />, label: t("audit") } : null,
        ].filter(Boolean),
      } : null,
    ].filter(Boolean)
  }, [hasPermission, locale, t])

  const selectedKey = location.pathname === "/" ? "/"
    : location.pathname.startsWith("/customers/") ? "/customers"
    : location.pathname === "/sales/orders/reviews" ? "/sales/orders/reviews"
    : location.pathname.startsWith("/sales/orders/") ? "/sales/orders"
    : `/${location.pathname.split("/").filter(Boolean).slice(0, 2).join("/")}`
  const initials = `${principal?.user.name?.[0] || ""}${principal?.user.surname?.[0] || ""}`.toUpperCase() || "A"
  const environment = import.meta.env.VITE_ENVIRONMENT || import.meta.env.MODE
  const notificationItems = dashboard ? [
    ...(hasPermission("orders.read") ? [{ key: "payments", count: dashboard.metrics.failed_payments, label: locale === "ru" ? "Проблемные оплаты" : "Payment issues", path: "/sales/orders?payment_status=failed" }] : []),
    ...(hasPermission("reviews.read") ? [{ key: "reviews", count: dashboard.metrics.pending_reviews, label: locale === "ru" ? "Отзывы на модерации" : "Reviews awaiting moderation", path: "/content/reviews?status=pending" }] : []),
    ...(hasPermission("integrations.read") ? [{ key: "integrations", count: dashboard.metrics.integration_errors, label: locale === "ru" ? "Ошибки интеграций" : "Integration errors", path: "/integrations?status=error" }] : []),
    ...(hasPermission("catalog.read") ? [{ key: "stock", count: dashboard.metrics.low_stock_variants, label: locale === "ru" ? "Низкие остатки" : "Low stock", path: "/catalog/products?low_stock=true" }] : []),
    ...(hasPermission("tasks.read") ? [{ key: "tasks", count: dashboard.metrics.overdue_tasks, label: locale === "ru" ? "Просроченные задачи" : "Overdue tasks", path: "/tasks?overdue=true" }] : []),
  ].filter((item) => item.count > 0) : []
  const notificationCount = notificationItems.reduce((total, item) => total + item.count, 0) + (alerts.data?.unread_count || 0)
  const searchOptions = (searchResults?.items || []).map((item) => ({
    value: item.path,
    label: (
      <div className="search-option">
        <div><strong>{item.title}</strong><span>{item.subtitle}</span></div>
        <Tag bordered={false}>{domainLabel(item.type, locale)}</Tag>
      </div>
    ),
  }))

  return (
    <Layout className="admin-shell">
      <Sider width={248} collapsedWidth={76} collapsed={collapsed} trigger={null} className="admin-sider">
        <div className="sidebar-brand">
          <div className="brand-mark brand-mark-small">E</div>
          {!collapsed ? <div><strong>Elixir Shop</strong><span>{domainLabel("admin", locale)}</span></div> : null}
        </div>
        <Menu
          mode="inline"
          items={items}
          selectedKeys={[selectedKey]}
          defaultOpenKeys={["sales", "crm", "catalog", "content", "marketing", "settings"]}
          onClick={({ key }) => key.startsWith("/") && navigate(key)}
        />
        <div className="sidebar-footer">
          {!collapsed ? <><span className="status-dot" /> <span>{t("environment")}: {domainLabel(environment, locale)}</span></> : <span className="status-dot" />}
        </div>
      </Sider>
      <Layout>
        <Header className="admin-header">
          <Button type="text" className="mobile-menu-trigger" icon={<MenuUnfoldOutlined />}
            aria-label={locale === "ru" ? "Открыть меню" : "Open navigation"} aria-expanded={mobileMenuOpen} onClick={() => setMobileMenuOpen(true)} />
          <Button type="text" className="collapse-button" aria-label={locale === "ru" ? "Переключить боковое меню" : "Toggle sidebar"} aria-expanded={!collapsed} icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />} onClick={() => setCollapsed((value) => !value)} />
          <AutoComplete
            className="global-search"
            value={search}
            options={searchOptions}
            onChange={setSearch}
            onSelect={(path) => { navigate(path); setSearch("") }}
          >
            <Input prefix={<SearchOutlined />} placeholder={t("search")} allowClear />
          </AutoComplete>
          <Space size={12} className="header-actions">
            <Segmented
              size="small"
              value={locale}
              options={[{ label: "RU", value: "ru" }, { label: "EN", value: "en" }]}
              onChange={(value) => {
                const nextLocale = value as "ru" | "en"
                setLocale(nextLocale)
                void apiRequest("/auth/me/locale", { method: "PATCH", body: JSON.stringify({ locale: nextLocale }) }).catch(() => undefined)
              }}
            />
            <Badge count={notificationCount} overflowCount={99} size="small"><Button type="text" icon={<BellOutlined />} aria-label={locale === "ru" ? "Уведомления" : "Notifications"} onClick={() => setNotificationCenterOpen(true)} /></Badge>
            <Dropdown
              trigger={["click"]}
              menu={{ items: [{ key: "logout", icon: <LogoutOutlined />, label: t("logout"), onClick: () => void logout() }] }}
            >
              <button className="profile-button" aria-label={locale === "ru" ? "Меню профиля" : "Profile menu"}>
                <Avatar>{initials}</Avatar>
                <span><Typography.Text strong>{principal?.user.name} {principal?.user.surname}</Typography.Text><Typography.Text type="secondary">{domainLabel(principal?.roles[0] || "admin", locale)}</Typography.Text></span>
              </button>
            </Dropdown>
          </Space>
        </Header>
        <Content className="admin-content"><Outlet /></Content>
      </Layout>
      <Drawer placement="left" width="min(300px, 88vw)" title="Elixir Shop" open={mobileMenuOpen}
        onClose={() => setMobileMenuOpen(false)} styles={{ body: { padding: 0 } }}>
        <Menu mode="inline" items={items} selectedKeys={[selectedKey]} defaultOpenKeys={["sales", "crm", "catalog", "content", "marketing", "settings"]}
          onClick={({key}) => { if (key.startsWith("/")) { navigate(key); setMobileMenuOpen(false) } }} />
      </Drawer>
      <Drawer
        title={locale === "ru" ? "Центр внимания" : "Attention center"}
        open={notificationCenterOpen}
        width={420}
        onClose={() => setNotificationCenterOpen(false)}
      >
        {alerts.data?.items.length ? <>
          <List
            dataSource={alerts.data.items}
            renderItem={(item) => (
              <List.Item actions={[<Button key="open" type="link" onClick={() => {
                if (!item.is_read) void apiRequest(`/alerts/${item.id}/read`, { method: "POST" }).then(() => alerts.refetch())
                if (item.path) navigate(item.path)
                setNotificationCenterOpen(false)
              }}>{t("open")}</Button>]}>
                <List.Item.Meta
                  avatar={<span className={`alert-dot alert-dot-${item.severity}`} />}
                  title={<Space>{locale === "ru" ? item.title_ru : item.title_en}{!item.is_read ? <Tag color="blue">{locale === "ru" ? "Новое" : "New"}</Tag> : null}</Space>}
                  description={item.message}
                />
              </List.Item>
            )}
          />
          {notificationItems.length ? <Divider /> : null}
        </> : null}
        {notificationItems.length ? (
          <List
            dataSource={notificationItems}
            renderItem={(item) => (
              <List.Item actions={[<Button key="open" type="link" onClick={() => { navigate(item.path); setNotificationCenterOpen(false) }}>{t("open")}</Button>]}>
                <List.Item.Meta title={item.label} description={`${item.count}`} />
              </List.Item>
            )}
          />
        ) : !alerts.data?.items.length ? <Empty description={locale === "ru" ? "Нет новых проблем" : "No new issues"} /> : null}
      </Drawer>
    </Layout>
  )
}
