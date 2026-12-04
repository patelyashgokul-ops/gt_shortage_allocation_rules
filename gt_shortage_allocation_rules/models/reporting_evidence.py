# Copyright 2026 Golok Technology
from markupsafe import Markup, escape
from odoo import _, api, fields, models


class AuditPresentation(models.Model):
    _inherit = 'gt.allocation.event'

    evidence_summary = fields.Html(compute='_compute_evidence_summary', sanitize=True)

    @api.depends('old_values', 'new_values')
    def _compute_evidence_summary(self):
        # Deliberately whitelist business quantities. Never render arbitrary
        # payload keys, stock identities, fingerprints or nested security data.
        labels = {'authorization': _('Valid Authorization'), 'native_reserved': _('Native Reservation'),
                  'actual_native_release': _('Physical Reservation Released'), 'retired_authorization': _('Authorization Retired'),
                  'applied': _('Historical Applied'), 'delivered': _('Attributed Delivered'), 'released': _('Released'),
                  'cancelled': _('Cancelled'), 'remaining': _('Remaining Authorization'), 'review_revision': _('Review Revision')}
        for event in self:
            old, new = event.old_values or {}, event.new_values or {}
            rows = []
            for key, label in labels.items():
                if key not in old and key not in new:
                    continue
                before, after = old.get(key), new.get(key)
                if not all(value is None or isinstance(value, (str, int, float, bool)) for value in (before, after)):
                    continue
                rows.append(Markup('<tr><th>%s</th><td>%s</td><td>%s</td></tr>') % (escape(label), escape(str(before) if before is not None else '—'), escape(str(after) if after is not None else '—')))
            if rows:
                event.evidence_summary = Markup('<table class="table table-sm"><thead><tr><th>%s</th><th>%s</th><th>%s</th></tr></thead><tbody>%s</tbody></table>') % (_('Measure'), _('Before'), _('After'), Markup('').join(rows))
            else:
                event.evidence_summary = Markup('<p>%s</p>') % _('Review the event reason, linked allocation and execution reference for the business decision. Detailed original evidence is available to authorized auditors.')
