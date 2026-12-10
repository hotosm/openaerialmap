import { useEffect, useRef } from "react";

import { ANNOUNCEMENT_URL, UPLOADER_URL } from "./browse/utils/constants";
import { appUrl } from "./appUrl";
import { HANKO_URL } from "./auth";

// Keep these tabs aligned with backend/uploader-api/app/templates/layout.html.

interface HeaderTabItem {
  label: string;
  href?: string;
  clickEvent?: () => void;
}

// `items` opens a submenu under the tab, one level deep.
interface HeaderTab extends HeaderTabItem {
  items?: HeaderTabItem[];
}

const HEADER_TABS: HeaderTab[] = [
  { label: "Home", href: appUrl("/"), clickEvent: () => (window.location.href = appUrl("/")) },
  {
    label: "Browse",
    href: appUrl("/browse"),
    clickEvent: () => (window.location.href = appUrl("/browse")),
  },
  {
    label: "Contribute",
    href: appUrl("/contribute"),
    clickEvent: () => (window.location.href = appUrl("/contribute")),
    items: [
      { label: "Upload", href: UPLOADER_URL },
      { label: "Manage", href: `${UPLOADER_URL}/imagery` },
    ],
  },
];

// hot-header is a web component: `title`/`logo` are attributes (see
// global.d.ts), but `tabs` is a JS property assigned via ref after mount.
type HotHeaderElement = HTMLElement & { tabs: HeaderTab[] };

export default function SiteHeader() {
  const headerRef = useRef<HotHeaderElement>(null);

  useEffect(() => {
    if (headerRef.current) {
      headerRef.current.tabs = HEADER_TABS;
      // The logo's link defaults to "/" inside the component, which leaves the
      // app when it is served from a subdirectory. Like `tabs`, this is a JS
      // property rather than an observed attribute.
      // NOTE: the logo's own link is hardcoded to "/" inside @hotosm/ui's
      // hot-header. Setting `top-link-href`, as either attribute or property,
      // does not change it, so clicking the logo leaves the app when it is
      // served from a subdirectory. Harmless in production, where "/" is the
      // app root. Needs fixing upstream in the component.
    }
  }, []);

  return (
    <>
      {/* Renders nothing when there is no active announcement. */}
      <hot-announcement src={ANNOUNCEMENT_URL} storage-key="oam-announcement" />

      <hot-header
        ref={headerRef}
        title="OpenAerialMap"
        logo={`${import.meta.env.BASE_URL}openaerialmap.svg`}
        size="s"
        tabs-center-align
      >
        <div slot="auth" className="oam-header-controls">
          <wa-dropdown class="oam-locale">
            <wa-button slot="trigger" appearance="plain" size="s" with-caret>
              EN
            </wa-button>
            <div className="oam-locale-menu">
              <button type="button" className="oam-locale-option oam-locale-option--active">
                English
              </button>
            </div>
          </wa-dropdown>
          <hot-tool-menu></hot-tool-menu>
          {HANKO_URL && (
            <hotosm-auth hanko-url={HANKO_URL} button-variant="filled" button-color="primary" />
          )}
        </div>
      </hot-header>
    </>
  );
}
