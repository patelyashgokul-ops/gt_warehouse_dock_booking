"""Durable notification intents. All mutations are private business services.

Warehouse revision updates serialize policy, lifecycle and queue creation under
PostgreSQL repeatable read. Serialization errors must reach the outer retry.
"""
from datetime import timedelta
import hashlib

from markupsafe import Markup
from psycopg2 import OperationalError, IntegrityError

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain
from odoo.tools import email_normalize

from .booking import ROLES
from .operations import DockOperations

BUSINESS = ('confirmed', 'rescheduled', 'cancelled')
ALERTS = ('late_arrival', 'excessive_waiting', 'active_overrun', 'no_show_candidate',
          'planned_slot_expired', 'effective_maintenance_conflict', 'cancelled_linked_transfer')
MANAGER = ROLES + 'group_dock_manager'


def valid_owner(user, booking, manager=False):
    return bool(user and user.active and not user.share and booking.company_id in user.company_ids
                and (not manager or user.has_group(MANAGER))
                and booking.with_user(user).with_context(allowed_company_ids=[booking.company_id.id]).has_access('read'))


class NotificationSchedule(models.Model):
    _inherit = 'gt.dock.schedule'

    notification_internal = fields.Boolean(string='Enable operational activities', default=False, groups=MANAGER)
    notification_external = fields.Boolean(string='Enable external email', default=False, groups=MANAGER)
    notification_confirmed = fields.Boolean(string='Confirmation emails', groups=MANAGER)
    notification_rescheduled = fields.Boolean(string='Rescheduling emails', groups=MANAGER)
    notification_cancelled = fields.Boolean(string='Cancellation emails', groups=MANAGER)
    notification_late_arrival = fields.Boolean(string='Late arrival', default=True, groups=MANAGER)
    notification_excessive_waiting = fields.Boolean(string='Excessive waiting', default=True, groups=MANAGER)
    notification_active_overrun = fields.Boolean(string='Dock overrun', default=True, groups=MANAGER)
    notification_no_show_candidate = fields.Boolean(string='No-show review', default=True, groups=MANAGER)
    notification_planned_slot_expired = fields.Boolean(string='Overdue not started', default=True, groups=MANAGER)
    notification_effective_maintenance_conflict = fields.Boolean(string='Active maintenance conflict', default=True, groups=MANAGER)
    notification_cancelled_linked_transfer = fields.Boolean(string='Cancelled linked transfer', default=True, groups=MANAGER)
    notification_owner_id = fields.Many2one('res.users', string='Notification owner', groups=MANAGER)
    notification_manager_ids = fields.Many2many('res.users', 'gt_dock_notify_manager_rel', string='Manager fallback recipients', groups=MANAGER)
    notification_partner_ids = fields.Many2many('res.partner', 'gt_dock_notify_partner_rel', string='Authorized external contacts', groups=MANAGER,
        help='Only the booking carrier or booking contact in this allowlist can receive business emails. No followers are subscribed.')
    notification_scan_id = fields.Integer(readonly=True, copy=False, groups=MANAGER)
    notification_event_scan_id = fields.Integer(readonly=True, copy=False, groups=MANAGER)

    @api.model_create_multi
    def create(self, vals_list):
        if any('default_' + k in self.env.context or any(k in v for v in vals_list) for k in ('notification_scan_id', 'notification_event_scan_id')):
            raise AccessError(self.env._('The notification scan cursor is internal.'))
        return super().create(vals_list)

    def write(self, vals):
        if {'notification_scan_id', 'notification_event_scan_id'} & vals.keys():
            raise AccessError(self.env._('The notification scan cursor is internal.'))
        return super().write(vals)

    def _set_notification_cursor(self, name, value):
        self.ensure_one()
        if name not in ('notification_scan_id', 'notification_event_scan_id'):
            raise ValueError('Unknown notification cursor')
        # Warehouse already protected. Cursor bookkeeping cannot affect reservations.
        # Avoid configuration chatter and revalidating all future slots on each cron.
        from odoo.tools import SQL
        self.flush_recordset([name])
        self.env.cr.execute(SQL('UPDATE gt_dock_schedule SET %s = %s WHERE id = %s',
                                SQL.identifier(name), value, self.id))
        self.invalidate_recordset([name])

    @api.constrains('notification_owner_id', 'notification_manager_ids', 'notification_partner_ids', 'company_id')
    def _validate_notification_recipients(self):
        for s in self:
            for user in s.notification_owner_id | s.notification_manager_ids:
                if (not user.active or user.share or s.company_id not in user.company_ids
                        or not any(user.has_group(ROLES + 'group_dock_' + role)
                                   for role in ('scheduler', 'gate_operator', 'operator', 'manager'))
                        or (user in s.notification_manager_ids and not user.has_group(MANAGER))):
                    raise ValidationError(self.env._('Notification recipients must be authorized internal dock users in the warehouse company.'))
            for p in s.notification_partner_ids:
                if (p.company_id and p.company_id != s.company_id) or not p.active or not email_normalize(p.email) or any(c in p.email for c in '\r\n'):
                    raise ValidationError(self.env._('External contacts require a valid single email and a compatible company.'))


class DockNotification(models.Model):
    _name = 'gt.dock.notification'
    _description = 'Dock Notification History'
    _order = 'id desc'
    _check_company_auto = True
    _rec_name = 'summary'

    company_id = fields.Many2one('res.company', required=True, index=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict', index=True)
    booking_id = fields.Many2one('gt.dock.booking', required=True, check_company=True, ondelete='restrict', index=True)
    event_id = fields.Many2one('gt.dock.event', check_company=True, ondelete='restrict', index=True)
    notification_type = fields.Selection([(k, k.replace('_', ' ').title()) for k in BUSINESS + ALERTS], required=True, index=True)
    channel = fields.Selection([('email', 'Email'), ('activity', 'Activity')], required=True)
    recipient_user_id = fields.Many2one('res.users', ondelete='restrict')
    recipient_partner_id = fields.Many2one('res.partner', ondelete='restrict', groups=MANAGER)
    recipient_email = fields.Char(groups=MANAGER)
    recipient_identity = fields.Char(required=True)
    episode_identity = fields.Char(required=True)
    deduplication_key = fields.Char(required=True, index=True)
    state = fields.Selection([(s, s.title()) for s in ('pending', 'queued', 'completed', 'failed', 'skipped')], default='pending', required=True, index=True)
    condition_active = fields.Boolean(default=False, index=True)
    resolved_datetime = fields.Datetime()
    queued_datetime = fields.Datetime()
    last_attempt_datetime = fields.Datetime()
    next_retry_datetime = fields.Datetime(index=True)
    attempt_count = fields.Integer(default=0)
    mail_activity_id = fields.Many2one('mail.activity', ondelete='set null')
    mail_message_id = fields.Many2one('mail.message', ondelete='set null', groups=MANAGER)
    mail_mail_id = fields.Many2one('mail.mail', ondelete='set null', groups=MANAGER)
    last_error = fields.Char()
    summary = fields.Char(required=True)
    snapshot_html = fields.Html(readonly=True, groups=MANAGER)
    _dedup_unique = models.Constraint('UNIQUE(deduplication_key)', 'A notification intent already exists for this recipient and episode.')
    _processing_index = models.Index('(state, next_retry_datetime, id)')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su or domain.is_false():
            return domain
        return domain & Domain('booking_id', 'any!', self.env['gt.dock.booking']._search([]))

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._('Notifications are created only by authorized business services.'))

    def write(self, vals):
        raise AccessError(self.env._('Notification evidence is managed by its processor.'))

    def unlink(self):
        raise AccessError(self.env._('Notification history cannot be deleted.'))

    def _set(self, **vals):
        return super(DockNotification, self.sudo()).write(vals)

    @api.model
    def _intent(self, booking, kind, episode, channel, user=None, partner=None, event=None):
        recipient = 'user:%s' % user.id if user else ('partner:%s:%s' % (partner.id, email_normalize(partner.email)) if partner else 'missing')
        key = hashlib.sha256(('%s|%s|%s|%s|%s' % (booking.id, kind, episode, channel, recipient)).encode()).hexdigest()
        existing = self.sudo().search([('deduplication_key', '=', key)], limit=1)
        if existing:
            return existing
        summary = self.env._('Dock appointment %s — %s', booking.name, kind.replace('_', ' '))
        vals = dict(company_id=booking.company_id.id, warehouse_id=booking.warehouse_id.id,
            booking_id=booking.id, event_id=event.id if event else False,
            notification_type=kind, episode_identity=str(episode), channel=channel,
            recipient_identity=recipient, deduplication_key=key, summary=summary,
            recipient_user_id=user.id if user else False, recipient_partner_id=partner.id if partner else False,
            recipient_email=email_normalize(partner.email) if partner else False,
            condition_active=channel == 'activity' and kind != 'late_arrival', state='pending' if user or partner else 'skipped',
            last_error=False if user or partner else self.env._('No authorized recipient configured.'))
        if event:
            envelope = event.notification_envelope or {}
            def local(value):
                if not value: return ''
                import pytz
                return pytz.UTC.localize(value).astimezone(pytz.timezone(event.warehouse_timezone or 'UTC')).strftime('%Y-%m-%d %H:%M %Z')
            content = [( self.env._('Company'), envelope.get('company_name', booking.company_id.name)), (self.env._('Appointment'), event.booking_reference),
                       (self.env._('Warehouse'), event.warehouse_label), (self.env._('Warehouse timezone'), event.warehouse_timezone),
                       (self.env._('Vehicle'), (event.operational_snapshot or {}).get('vehicle_registration', '')),
                       (self.env._('Operation'), envelope.get('operation_label', booking.operation_type)),
                       (self.env._('Company contact email'), envelope.get('company_email', '')),
                       (self.env._('Company contact phone'), envelope.get('company_phone', ''))]
            if kind in ('rescheduled', 'cancelled'):
                content += [(self.env._('Previous dock'), event.previous_dock_label),
                            (self.env._('Previous start'), local(event.previous_planned_start)), (self.env._('Previous end'), local(event.previous_planned_end))]
            if kind != 'cancelled':
                content += [(self.env._('Dock'), event.new_dock_label), (self.env._('Start'), local(event.new_planned_start)), (self.env._('End'), local(event.new_planned_end))]
            vals['snapshot_html'] = Markup('<div>%s<p>%s</p></div>') % (Markup('').join(
                Markup('<p><strong>%s:</strong> %s</p>') % (label, value or '') for label, value in content),
                self.env._('Please quote the booking reference on arrival. Contact the warehouse to coordinate this appointment.'))
        return super(DockNotification, self.sudo()).create(vals)

    @api.model
    def _schedule(self, booking):
        return self.env['gt.dock.schedule'].sudo().search([('warehouse_id', '=', booking.warehouse_id.id)], limit=1)

    @api.model
    def _owners(self, booking, schedule, manager=False):
        candidates = schedule.notification_owner_id | booking.responsible_user_id
        for user in candidates:
            if valid_owner(user, booking, manager):
                return user
        return schedule.notification_manager_ids.filtered(lambda u: valid_owner(u, booking, True))

    @api.model
    def _event_intents(self, booking, event):
        s = self._schedule(booking)
        kind = event.event_type
        envelope = event.notification_envelope or {}
        if kind in BUSINESS and envelope.get('external_enabled'):
            if kind == 'cancelled' and event.previous_state == 'draft': return
            partners = self.env['res.partner'].sudo().browse([p[0] for p in envelope['external']])
            for partner in partners:
                self._intent(booking, kind, 'event:%s' % event.id, 'email', partner=partner, event=event)
            if not partners:
                self._intent(booking, kind, 'event:%s' % event.id, 'email', event=event)
        if kind == 'arrived' and envelope.get('late_enabled'):
            snap = event.operational_snapshot
            arrival = fields.Datetime.to_datetime(snap.get('actual_arrival'))
            if arrival and arrival > event.new_planned_start + timedelta(minutes=snap.get('effective_late_grace', 0)):
                owners = self.env['res.users'].sudo().browse(envelope['late'])
                for user in owners:
                    self._intent(booking, 'late_arrival', 'event:%s' % event.id, 'activity', user=user, event=event)
                if not owners:
                    self._intent(booking, 'late_arrival', 'event:%s' % event.id, 'activity', event=event)

    @api.model
    def _episode(self, booking, kind):
        # Revision changes only on legitimate rescheduling, never on refresh or acknowledgment.
        return 'plan:%s' % booking.reschedule_count

    @api.model
    def _reconcile(self, bookings, cutoff):
        metrics = bookings._operational_metrics_at(cutoff)
        for b in bookings:
            s = self._schedule(b)
            existing = self.sudo().search([('booking_id', '=', b.id), ('channel', '=', 'activity'), ('condition_active', '=', True)])
            codes = set(metrics[b.id]['exception_codes'])
            enabled = {k for k in ALERTS if s and s.notification_internal and s['notification_' + k]}
            for n in existing:
                if n.notification_type == 'late_arrival':
                    continue  # historical event notification; acknowledgment is separate from classification
                if n.notification_type not in codes & enabled or n.episode_identity != self._episode(b, n.notification_type):
                    n._resolve(cutoff)
            for kind in (codes & enabled) - {'late_arrival'}:
                owners = self._owners(b, s, manager=kind == 'no_show_candidate')
                # Existing episode survives recipient changes and manual acknowledgment.
                if self.sudo().search_count([('booking_id', '=', b.id), ('notification_type', '=', kind),
                    ('episode_identity', '=', self._episode(b, kind))], limit=1): continue
                for user in owners:
                    self._intent(b, kind, self._episode(b, kind), 'activity', user=user)
                if not owners:
                    self._intent(b, kind, self._episode(b, kind), 'activity')

    def _resolve(self, cutoff):
        if self.mail_activity_id.exists():
            self.mail_activity_id.action_feedback(feedback=self.env._('Dock condition resolved.'))
        self._set(condition_active=False, resolved_datetime=cutoff,
                  state='skipped' if self.state in ('pending', 'failed') else self.state,
                  next_retry_datetime=False)

    @api.model
    def _cron_monitor(self):
        self = self.with_context(allowed_company_ids=self.env['res.company'].search([]).ids)
        cutoff = fields.Datetime.now()
        self.env['gt.dock.door']._lock_warehouses(self.env['gt.dock.schedule'].with_context(active_test=False).search([]).warehouse_id)
        # Explicit company contexts; cursor rotates bounded batches rather than starving later records.
        for company in self.env['res.company'].search([]):
            service = self.with_company(company).with_context(allowed_company_ids=[company.id])
            for s in service.env['gt.dock.schedule'].with_context(active_test=False).search([('company_id', '=', company.id)]):
                service.env['gt.dock.door']._lock_warehouses(s.warehouse_id)
                s.invalidate_recordset()
                Booking = service.env['gt.dock.booking']
                domain = [('warehouse_id', '=', s.warehouse_id.id), '|',
                    ('state', 'in', ['confirmed', 'arrived', 'in_progress', 'operation_completed']),
                    ('notification_ids.condition_active', '=', True)]
                batch = Booking.search(domain + [('id', '>', s.notification_scan_id)], order='id', limit=200)
                if not batch:
                    batch = Booking.search(domain, order='id', limit=200)
                service._reconcile(batch, cutoff)
                s._set_notification_cursor('notification_scan_id', batch[-1].id if batch else 0)

    @api.model
    def _drain_events(self):
        self = self.with_context(allowed_company_ids=self.env['res.company'].search([]).ids)
        self.env['gt.dock.door']._lock_warehouses(self.env['gt.dock.schedule'].with_context(active_test=False).search([]).warehouse_id)
        for company in self.env['res.company'].search([]):
            service = self.with_company(company).with_context(allowed_company_ids=[company.id])
            schedules = service.env['gt.dock.schedule'].with_context(active_test=False).search([('company_id', '=', company.id)])
            service.env['gt.dock.door']._lock_warehouses(schedules.warehouse_id)
            for s in schedules:
                s.invalidate_recordset()
                events = service.env['gt.dock.event'].search([('company_id', '=', company.id),
                    ('notification_requested', '=', True),
                    ('booking_id.warehouse_id', '=', s.warehouse_id.id), ('id', '>', s.notification_event_scan_id)], order='id', limit=200)
                for event in events:
                    if event.notification_envelope:
                        service._event_intents(event.booking_id, event)
                if events:
                    s._set_notification_cursor('notification_event_scan_id', events[-1].id)

    def _eligible(self, cutoff):
        self.ensure_one()
        b, kind = self.booking_id, self.notification_type
        s = self._schedule(b)
        if not s or not s['notification_' + kind]: return False
        if self.channel == 'email':
            p = self.recipient_partner_id
            if not (s.notification_external and p.active and p in s.notification_partner_ids
                    and p in (b.carrier_id | b.partner_id) and (not p.company_id or p.company_id == b.company_id)
                    and self.recipient_email == email_normalize(p.email) and not any(c in (p.email or '') for c in '\r\n')): return False
            if [p.id, self.recipient_email] not in (self.event_id.notification_envelope or {}).get('external', []): return False
            latest = b.event_ids.filtered(lambda e: e.event_type in BUSINESS).sorted('id')[-1:]
            return latest == self.event_id and (kind == 'cancelled' or b.state == 'confirmed')
        if not s.notification_internal or not valid_owner(self.recipient_user_id, b, kind == 'no_show_candidate'): return False
        if self.recipient_user_id not in self._owners(b, s, kind == 'no_show_candidate'): return False
        if kind == 'late_arrival': return True  # original arrival classification, not a recalculated historical flag
        return self.episode_identity == self._episode(b, kind) and kind in b._operational_metrics_at(cutoff)[b.id]['exception_codes']

    def _prepare(self, cutoff):
        self.ensure_one()
        if not self._eligible(cutoff):
            if self.channel == 'activity': self._resolve(cutoff)
            self._set(state='skipped', last_error=self.env._('Disabled, obsolete, or no longer authorized.'), next_retry_datetime=False)
            return
        if self.channel == 'email':
            template = self.env.ref(ROLES + 'mail_template_dock_' + self.notification_type)
            mail_id = template.with_company(self.company_id).send_mail(self.id, force_send=False,
                email_values={'email_to': self.recipient_email, 'recipient_ids': [(5, 0, 0)],
                              'email_cc': False, 'auto_delete': False})
            mail = self.env['mail.mail'].browse(mail_id)
            self._set(mail_mail_id=mail.id, mail_message_id=mail.mail_message_id.id)
        else:
            metrics = self.booking_id._operational_metrics_at(cutoff)[self.booking_id.id]
            b = self.booking_id
            note = Markup('<p>%s</p><p>%s | %s</p><p>%s</p><p>%s</p>') % (
                self.summary, b.vehicle_registration, b.dock_id.display_name,
                self.env._('Waiting: %s minutes; overrun: %s minutes. Threshold: %s minutes.',
                    metrics['live_waiting_minutes'] if metrics['live_waiting_minutes'] is not None else '—',
                    metrics['live_overrun_minutes'] if metrics['live_overrun_minutes'] is not None else '—', b.effective_waiting_threshold),
                self.env._('Review the appointment and coordinate the authorized operation. Automation does not change its state.'))
            activity = self.env['mail.activity'].with_context(mail_activity_quick_update=True).create(dict(
                res_model_id=self.env['ir.model']._get_id('gt.dock.booking'), res_id=b.id,
                activity_type_id=self.env.ref('mail.mail_activity_data_todo').id,
                user_id=self.recipient_user_id.id, summary=self.summary, note=note,
                date_deadline=fields.Date.to_date(cutoff)))
            self._set(mail_activity_id=activity.id)
        self._set(state='queued', queued_datetime=cutoff, last_error=False, next_retry_datetime=False)

    @api.model
    def _cron_process(self):
        self._drain_events()
        cutoff = fields.Datetime.now()
        for company in self.env['res.company'].search([]):
            service = self.with_company(company).with_context(allowed_company_ids=[company.id])
            records = service.search([('company_id', '=', company.id), ('state', 'in', ['pending', 'failed']),
                ('attempt_count', '<', 3), '|', ('next_retry_datetime', '=', False), ('next_retry_datetime', '<=', cutoff)], order='warehouse_id,id', limit=200)
            # Collect ALL warehouses before any per-record work; matches lifecycle lock order.
            queued = service.search([('company_id', '=', company.id), ('state', '=', 'queued'),
                '|', ('channel', '=', 'email'), '|', ('mail_activity_id', '=', False), ('mail_activity_id.active', '=', False)],
                order='warehouse_id,id', limit=200)
            service.env['gt.dock.door']._lock_warehouses(records.warehouse_id | queued.warehouse_id)
            service._process_pending(records, cutoff)
            for n in queued:
                if n.channel == 'activity':
                    if not n.mail_activity_id.exists() or not n.mail_activity_id.active:
                        n._set(state='completed')  # acknowledgment; identity remains durable
                elif n.mail_mail_id.state == 'sent':
                    n._set(state='completed')  # SMTP accepted, not inbox delivery/read
                elif n.mail_mail_id.state in ('exception', 'cancel'):
                    n._set(state='failed', attempt_count=3, last_error=self.env._('Mail queue failed or cancelled. Review outgoing mail; automatic resend is disabled.'))
                elif not n.mail_mail_id:
                    n._set(state='failed', attempt_count=3, last_error=self.env._('Mail queue evidence missing; delivery is uncertain. Do not resend without review.'))

    @api.model
    def _process_pending(self, records, cutoff):
        self.env['gt.dock.door']._lock_warehouses(records.warehouse_id)
        records.invalidate_recordset()
        for n in records:
            if n.state not in ('pending', 'failed') or n.attempt_count >= 3: continue
            attempt = n.attempt_count + 1
            try:
                with self.env.cr.savepoint():
                    n._set(attempt_count=attempt, last_attempt_datetime=cutoff)
                    n._prepare(cutoff)
            except (OperationalError, IntegrityError):
                raise  # never continue with a stale transaction snapshot
            except Exception:
                # Do not persist arbitrary exception text, credentials or rendered bodies.
                n._set(state='failed', attempt_count=attempt, last_attempt_datetime=cutoff,
                    next_retry_datetime=cutoff + timedelta(minutes=5 * attempt) if attempt < 3 else False,
                    last_error=self.env._('Notification preparation failed. Manager: review recipient, template and mail configuration.'))

    def action_retry_preparation(self):
        if not self.env.user.has_group(MANAGER): raise AccessError(self.env._('Only Dock Managers can retry preparation.'))
        self.check_access('read')
        self.env['gt.dock.door']._lock_warehouses(self.warehouse_id)
        self.invalidate_recordset()
        for n in self:
            if n.state != 'failed' or n.mail_mail_id or n.queued_datetime:
                raise ValidationError(self.env._('Only failed preparation with no prior queue creation can be retried. Review uncertain delivery in the standard mail queue.'))
            n._set(state='pending', attempt_count=0, next_retry_datetime=False, last_error=False)
        return True


class NotificationBooking(models.Model):
    _inherit = 'gt.dock.booking'

    notification_ids = fields.One2many('gt.dock.notification', 'booking_id', readonly=True)
    _controlled = DockOperations._controlled | {'notification_ids'}

    def _event(self, kind, **kwargs):
        event = super()._event(kind, **kwargs)
        # Lifecycle has no dependency on mail, template rendering or intent processing.
        # The immutable event envelope itself is the transactional outbox.
        return event


class NotificationEvent(models.Model):
    _inherit = 'gt.dock.event'

    notification_envelope = fields.Json(readonly=True, groups=MANAGER)
    notification_requested = fields.Boolean(readonly=True, index=True, groups=MANAGER)
    _notification_outbox = models.Index('(id, booking_id) WHERE notification_requested')

    @api.model
    def _record_event(self, values):
        b = self.env['gt.dock.booking'].sudo().browse(values['booking_id'])
        service = self.env['gt.dock.notification']
        s = service._schedule(b)
        kind = values['event_type']
        envelope = {}
        if s and kind in BUSINESS and s.notification_external and s['notification_' + kind] and not (kind == 'cancelled' and values.get('previous_state') == 'draft'):
            partners = ((b.carrier_id | b.partner_id) & s.notification_partner_ids).filtered(lambda p:
                p.active and (not p.company_id or p.company_id == b.company_id) and email_normalize(p.email) and not any(c in p.email for c in '\r\n'))
            envelope['external'] = [[p.id, email_normalize(p.email)] for p in partners]
            envelope['external_enabled'] = True
        if s and kind == 'arrived' and s.notification_internal and s.notification_late_arrival:
            envelope['late'] = service._owners(b, s).ids
            envelope['late_enabled'] = True
        if envelope:
            envelope.update(company_name=b.company_id.name, company_email=b.company_id.email or '',
                company_phone=b.company_id.phone or '',
                operation_label=dict(b._fields['operation_type']._description_selection(self.env)).get(b.operation_type, ''))
        return super()._record_event(dict(values, notification_envelope=envelope, notification_requested=bool(envelope)))


class NotificationMail(models.Model):
    _inherit = 'mail.mail'

    def _dock_dispatch_allowed(self):
        """Last policy check at standard queue dispatch, not merely at preparation."""
        notifications = self.env['gt.dock.notification'].sudo().search([('mail_mail_id', 'in', self.ids)])
        scoped = notifications.with_context(allowed_company_ids=notifications.company_id.ids)
        if scoped:
            scoped.env['gt.dock.door']._lock_warehouses(scoped.warehouse_id)
        allowed = self
        cutoff = fields.Datetime.now()
        for n in scoped:
            n.booking_id.invalidate_recordset()
            n._schedule(n.booking_id).invalidate_recordset()
            mail = n.mail_mail_id
            if mail.state != 'outgoing': continue
            # Also reject administrator edits which broaden the captured recipient.
            if (not n._eligible(cutoff) or mail.email_to != n.recipient_email or mail.email_cc
                    or mail.recipient_ids or mail.recipient_cc_ids):
                mail.write({'state': 'cancel'})
                n._set(state='skipped', last_error=self.env._('Suppressed before dispatch: obsolete or unauthorized instructions.'))
                allowed -= mail
        return allowed

    def _send(self, auto_commit=False, raise_exception=False, smtp_session=None, alias_domain_id=False,
              mail_server=False, post_send_callback=None):
        if auto_commit:
            # Standard Odoo owns per-mail commits. Reacquire/revalidate after each boundary.
            result = True
            for mail in self:
                allowed = mail._dock_dispatch_allowed()
                if allowed:
                    result = super(NotificationMail, allowed)._send(auto_commit=auto_commit, raise_exception=raise_exception,
                        smtp_session=smtp_session, alias_domain_id=alias_domain_id, mail_server=mail_server,
                        post_send_callback=post_send_callback)
            return result
        allowed = self._dock_dispatch_allowed()
        return super(NotificationMail, allowed)._send(auto_commit=auto_commit, raise_exception=raise_exception,
            smtp_session=smtp_session, alias_domain_id=alias_domain_id, mail_server=mail_server,
            post_send_callback=post_send_callback)
