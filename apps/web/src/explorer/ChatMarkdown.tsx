import { Children, isValidElement, memo, useEffect, useId, useRef, useState, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { Check, Copy } from "lucide-react";
import "./markdown.css";

function safeUrl(value: string): string | undefined {
  if (value.startsWith("#")) return value;
  try {
    const url = new URL(value);
    if (["https:", "http:", "mailto:"].includes(url.protocol)) return url.href;
  } catch { /* Relative paths in model output have no reliable document base. */ }
  return undefined;
}

function CodeBlock({ children }: { children: ReactNode }) {
  const pre = useRef<HTMLPreElement>(null);
  const [status, setStatus] = useState<"idle" | "copied" | "failed">("idle");
  const code = Children.toArray(children).find(child => isValidElement<{ className?: string }>(child));
  const language = isValidElement<{ className?: string }>(code)
    ? code.props.className?.match(/(?:^|\s)language-([^\s]+)/)?.[1] : undefined;
  useEffect(() => {
    if (status === "idle") return;
    const timer = window.setTimeout(() => setStatus("idle"), 2500);
    return () => window.clearTimeout(timer);
  }, [status]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(pre.current?.textContent ?? "");
      setStatus("copied");
    } catch { setStatus("failed"); }
  }
  const label = status === "copied" ? "已复制" : status === "failed" ? "复制失败，请手动选择代码" : "复制代码";
  return <div className="chat-code-block">
    <div className="chat-code-heading"><span>{language || "code"}</span>
      <span className="chat-copy-status" role="status">{status !== "idle" ? label : ""}</span>
      <button type="button" title={label} aria-label={label} onClick={() => void copy()}>
        {status === "copied" ? <Check size={15} /> : <Copy size={15} />}
      </button>
    </div>
    <pre ref={pre} tabIndex={0} aria-label="代码块">{children}</pre>
  </div>;
}

const components: Components = {
  a: ({ href, children, title, id, ...props }) => href
    ? <a href={href} title={title} id={id} target={href.startsWith("#") ? undefined : "_blank"}
        rel={href.startsWith("#") ? undefined : "noopener noreferrer nofollow"}
        aria-label={props["aria-label"]} aria-describedby={props["aria-describedby"]}>{children}</a>
    : <span>{children}</span>,
  // Model-provided image URLs must not make automatic third-party requests.
  img: ({ src, alt }) => typeof src === "string" && src
    ? <a href={src} target="_blank" rel="noopener noreferrer nofollow">{alt || "图片"}</a>
    : <span>{alt || "图片"}</span>,
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  table: ({ children }) => <div className="chat-table-scroll" role="region" aria-label="表格" tabIndex={0}>
    <table>{children}</table>
  </div>,
};

export default memo(function ChatMarkdown({ content }: { content: string }) {
  const id = useId();
  return <div className="chat-markdown">
    <Markdown remarkPlugins={[remarkGfm]} components={components} urlTransform={safeUrl} skipHtml
      remarkRehypeOptions={{ clobberPrefix: "chat-" + id + "-", footnoteLabel: "参考资料", footnoteBackLabel: "返回引用" }}>
      {content}
    </Markdown>
  </div>;
});
