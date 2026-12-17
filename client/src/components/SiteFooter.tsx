const ICP_NUMBER = "京ICP备2026005464号-2";
const ICP_URL = "https://beian.miit.gov.cn/";

export default function SiteFooter() {
  const { hostname } = window.location;
  if (hostname !== "aiactuary.cn" && hostname !== "www.aiactuary.cn") return null;

  return (
    <footer
      className="shrink-0 border-t border-border/60 bg-card/40 px-4 py-2.5 text-center text-xs text-muted-foreground"
      data-testid="site-footer"
    >
      <a
        href={ICP_URL}
        target="_blank"
        rel="noopener noreferrer"
        className="hover:text-foreground hover:underline underline-offset-2"
        data-testid="link-icp"
      >
        {ICP_NUMBER}
      </a>
    </footer>
  );
}
