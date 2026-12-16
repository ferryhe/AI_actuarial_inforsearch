/**
 * 站点页脚 —— 工信部 ICP 备案信息。
 *
 * 按规定网站底部必须标明备案号并链接到 beian.miit.gov.cn。
 * 同一备案号（京ICP备2026005464号-2）适用于 aiactuary.cn 及其子域：
 *   aiactuary.cn / www / marathon / mort / classroom / cross
 * 其他站点（marathon_calendar、IncidenceTables、actuarial-classroom）的页脚文案与此保持一致，
 * 改动时一起改。
 */
const ICP_NUMBER = "京ICP备2026005464号-2";
const ICP_URL = "https://beian.miit.gov.cn/";

export default function SiteFooter() {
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
