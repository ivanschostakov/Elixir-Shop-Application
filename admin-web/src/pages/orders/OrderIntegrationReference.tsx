import { LinkOutlined } from "@ant-design/icons"
import { Typography } from "antd"

type Props = {
  label: string
  reference: number | string | null
  href?: string | null
  linkText: string
}

export function OrderIntegrationReference({ label, reference, href, linkText }: Props) {
  return <div>
    <Typography.Text>{label}: </Typography.Text>
    {href
      ? <Typography.Link href={href} target="_blank" rel="noopener noreferrer" title={reference ? String(reference) : undefined}>
          <LinkOutlined aria-hidden="true" /> {linkText}
        </Typography.Link>
      : <Typography.Text>{reference || "—"}</Typography.Text>}
  </div>
}
