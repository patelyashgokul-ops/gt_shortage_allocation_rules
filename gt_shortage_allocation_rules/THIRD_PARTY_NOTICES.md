# Dependency and asset notices

Copyright 2026 Golok Technology. This addon's original code is distributed under
the Odoo Proprietary License v1.0 in LICENSE. The OPL permits licensed use and
modification; it does not permit redistributing copies of this addon.

The addon uses installed Odoo Community modules stock, sale_stock, mail and web
through inheritance, native ORM/APIs, templates and asset references. Their local
manifests and transitive module dependencies declare LGPL-3. They are not included
in the customer addon archive; retain the Odoo distribution's own license and
copyright files when deploying Odoo. LGPL library use permits a proprietary addon
subject to the dependency's license conditions. No Enterprise source is bundled.

Python's standard library and Odoo's installed psycopg2 PostgreSQL driver are
runtime dependencies. psycopg2 is LGPL with an OpenSSL exception; it is not copied
into this addon. No external Python library is vendored or installed by the addon.
The installed pytz runtime library is MIT licensed and MarkupSafe is BSD-3-Clause;
both are referenced through the server environment and are not bundled here.
Development-only test utilities and Playwright/PyMuPDF/profiling tools are excluded
from the customer distribution.

The dashboard imports Odoo's existing OWL/web services and native Chart.js asset
bundle. Chart.js is MIT licensed in the Odoo web distribution. It is not vendored
here. No external JavaScript, CDN, font, tracking service, icon pack or stock-image
package is required by the addon's production code.

Reports use the installed native Odoo PDF engine, report layouts and deployment
fonts. wkhtmltopdf and its dependencies retain their own distribution licenses
(wkhtmltopdf LGPLv3); no binary or font is bundled in this addon. System font
availability and glyph coverage are the deploying administrator's responsibility.

Any included promotional screenshots must be genuine captures of this addon with
fictional demonstration data, retaining Odoo UI attribution as applicable. Original
Golok branding assets must be accompanied by their release provenance. No third-party
endorsement, customer-logo license or proprietary asset right is implied.

These notices document the inspected dependencies and distributed scope; they do
not confer rights to third-party assets outside that scope or guarantee publisher
acceptance by a marketplace. The release evidence records source/license hashes.
