"""Keep generic mail/attachment exceptions inside dock configuration boundaries."""
from odoo import api, models, _
from odoo.fields import Domain
from odoo.exceptions import AccessError


DOCK_MODELS = ('gt.dock.door', 'gt.dock.schedule', 'gt.dock.block', 'gt.dock.booking', 'gt.dock.event', 'gt.dock.notification')


def dock_parent_access(env, model_field):
    allowed = Domain(model_field, 'not in', DOCK_MODELS)
    for name in DOCK_MODELS:
        parent = env[name].with_context(active_test=False)
        if parent.has_access('read'):
            allowed |= Domain(model_field, '=', name) & Domain('res_id', 'any!', parent._search([]))
    return allowed


class MailMessage(models.Model):
    _inherit = 'mail.message'

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        # Standard author/recipient exceptions must not bypass active-company or
        # addon-role restrictions. Keep the standard rules for unrelated mail.
        return domain & dock_parent_access(self.env, 'model')


class MailActivity(models.Model):
    _inherit = 'mail.activity'

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        # Standard assignee exceptions cannot widen the dock's parent access.
        return domain & dock_parent_access(self.env, 'res_model')


class IrAttachment(models.Model):
    _inherit = 'ir.attachment'

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        return domain & dock_parent_access(self.env, 'res_model')

    @api.model_create_multi
    def create(self, vals_list):
        defaults = self.default_get(['res_model', 'public', 'access_token'])
        for values in vals_list:
            if values.get('res_model', defaults.get('res_model')) in DOCK_MODELS and (
                    values.get('public', defaults.get('public')) or values.get('access_token', defaults.get('access_token'))):
                raise AccessError(_('Dock configuration attachments cannot be public or use share tokens.'))
        return super().create(vals_list)

    def write(self, vals):
        protected = self.filtered(lambda attachment: attachment.res_model in DOCK_MODELS)
        if protected and ({'res_model', 'res_id'} & vals.keys()):
            for attachment in protected:
                if vals.get('res_model', attachment.res_model) != attachment.res_model or vals.get('res_id', attachment.res_id) != attachment.res_id:
                    raise AccessError(_('Dock configuration attachments cannot be detached or reassigned.'))
        if protected or vals.get('res_model') in DOCK_MODELS:
            if vals.get('public') or vals.get('access_token'):
                raise AccessError(_('Dock configuration attachments cannot be public or use share tokens.'))
            if not protected and any(attachment.public or attachment.access_token for attachment in self):
                raise AccessError(_('Remove public access and share tokens before linking an attachment to dock configuration.'))
        return super().write(vals)
