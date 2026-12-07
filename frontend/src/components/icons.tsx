// 统一内联图标：16 网格 / 1.5px 描边 / 圆头端点，一套语言贯穿全站（替代 emoji）
interface IconProps {
  className?: string;
}

const base = {
  viewBox: "0 0 16 16",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.5,
  strokeLinecap: "round" as const,
  strokeLinejoin: "round" as const,
  "aria-hidden": true,
};

export function PlusIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M8 3.5v9M3.5 8h9" />
    </svg>
  );
}

export function MenuIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
    </svg>
  );
}

export function ChevronIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M6 3.5 10.5 8 6 12.5" />
    </svg>
  );
}

export function FolderIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M2 4.5c0-.55.45-1 1-1h3l1.5 1.5H13c.55 0 1 .45 1 1v6c0 .55-.45 1-1 1H3c-.55 0-1-.45-1-1v-7.5Z" />
    </svg>
  );
}

export function ArrowUpIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M8 13V3.5M3.5 8 8 3.5 12.5 8" />
    </svg>
  );
}

export function WarnIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="M8 2 15 13.5H1L8 2Z" />
      <path d="M8 6.5v3" />
      <path d="M8 11.8v.2" strokeWidth={2} />
    </svg>
  );
}

export function CloseIcon({ className }: IconProps) {
  return (
    <svg {...base} className={className}>
      <path d="m4 4 8 8M12 4l-8 8" />
    </svg>
  );
}

export function StopIcon({ className }: IconProps) {
  return (
    <svg viewBox="0 0 24 24" fill="currentColor" className={className} aria-hidden>
      <rect x="7" y="7" width="10" height="10" rx="2" />
    </svg>
  );
}

export function ThinkIcon({ className }: IconProps) {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className} aria-hidden>
      <path d="M12 3a6 6 0 0 0-6 6c0 2.2 1.2 3.6 2.4 4.8.7.7 1.1 1.4 1.1 2.2h5c0-.8.4-1.5 1.1-2.2C16.8 12.6 18 11.2 18 9a6 6 0 0 0-6-6Z" />
      <path d="M9.5 19h5M10.5 21.5h3" strokeLinecap="round" />
    </svg>
  );
}
