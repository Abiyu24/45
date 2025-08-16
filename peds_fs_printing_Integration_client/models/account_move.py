# -*- coding: utf-8 -*-
from odoo import models, fields, api, _, http
from odoo.exceptions import UserError
import logging
import requests

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = 'account.move'

    # Fiscal Fields
    fs_number = fields.Char(string='FS Number', readonly=True, help='Fiscal Invoice Number from POS')
    fs_timestamp = fields.Datetime(string='Timestamp', readonly=True, help='Timestamp of fiscal printing')
    fs_current_user = fields.Char(string='Current User', readonly=True, help='User who performed the action')
    fs_customer_name = fields.Char(string='Customer Name', readonly=True, help='Customer name from invoice')
    fs_machine_id = fields.Char(string='Machine ID', readonly=True, help='Fiscal printer machine ID')
    fs_ej_number = fields.Char(string='EJ Number', readonly=True, help='Electronic Journal Number')
    fs_transaction_id = fields.Char(string='FS Transaction ID', readonly=True, help='Sequential Transaction ID')

    @api.model
    def _get_transaction_sequence(self):
        """Get or create the transaction sequence."""
        sequence = self.env['ir.sequence'].search(
            [('code', '=', 'account.move.fs.transaction')],
            limit=1
        )
        if not sequence:
            sequence = self.env['ir.sequence'].create({
                'name': 'FS Transaction Sequence',
                'code': 'account.move.fs.transaction',
                'prefix': 'FST',
                'padding': 6,
                'company_id': self.env.company.id,
                'number_next': 1,
                'number_increment': 1,
            })
        return sequence

    def _get_next_transaction_id(self):
        """Return a unique next transaction ID from sequence."""
        sequence = self._get_transaction_sequence()
        return sequence.next_by_id()

    def _prepare_invoice_payload(self):
        """Prepare JSON payload for the Print to POS action."""
        self.ensure_one()

        # Ensure we have a transaction ID
        if not self.fs_transaction_id:
            self.fs_transaction_id = self._get_next_transaction_id()
            self.env.cr.commit()

        # Determine payment type
        paid_via = "Credit"
        payment_type = "Credit"

        if self.invoice_payment_term_id:
            payment_term_lines = self.invoice_payment_term_id.line_ids
            payment_term_name = self.invoice_payment_term_id.name or ""
            if any(line.days > 0 for line in payment_term_lines) or \
                    any(getattr(line, 'months', 0) > 0 for line in payment_term_lines):
                paid_via = "Credit"
                payment_type = "Credit"
            else:
                paid_via = "Cash"
                payment_type = "Cash"
                if "month" in payment_term_name.lower() or "credit" in payment_term_name.lower():
                    paid_via = "Credit"
                    payment_type = "Credit"
        else:
            if not self.invoice_date_due or self.invoice_date_due == self.invoice_date:
                paid_via = "Cash"
                payment_type = "Cash"

        return {
            "TenantId": "LH Investment 1",
            "ThirdPartyID": "Odoo",
            "TransactionID": self.fs_transaction_id,
            "ReferenceNumber": self.name,
            "PaymentType": payment_type,
            "PaidVia": paid_via,
            "PaymentReferenceNumber": self.payment_reference or "",
            "BuyerName": self.partner_id.name or "Unknown",
            "BuyerTaxIdNumber": self.partner_id.vat or "",
            "AddOnType": False,
            "AddOnValue": 0,
            "DiscountType": "fixed",
            "DiscountValue": 0,
            "UserName": self.env.user.name,
            "HeaderMemo": "",
            "FooterMemo": "",
            "TimeStamp": fields.Datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            "LineItem": [
                {
                    "ItemTransactionId": str(line.id),
                    "LineIndex": str(index + 1),
                    "ItemID": line.product_id.default_code or f"PROD{line.id}",
                    "ItemShortName": line.product_id.name or line.name,
                    "ItemDescription": line.name,
                    "UnitName": line.product_uom_id.name or "Unit",
                    "Quantity": line.quantity,
                    "UnitPrice": line.price_unit,
                    "TaxRate": line.tax_ids[0].amount if line.tax_ids else 0,
                    "AddOnType": "fixed",
                    "AddOnValue": 0,
                    "DiscountType": "fixed",
                    "DiscountValue": 0
                } for index, line in enumerate(self.invoice_line_ids)
            ]
        }

    def _update_fs_fields(self, response_content=None, transaction_id=None, fetch_from_printer=False):
        """Update FS fields from API response or directly from printer."""
        self.ensure_one()

        if fetch_from_printer:
            try:
                config = self.env['ir.config_parameter'].sudo()
                printer_host = config.get_param('fiscal_printer.host_address', 'http://localhost:8545').rstrip('/')
                api_key = config.get_param('fiscal_printer.api_key', '')

                status_url = f"{printer_host}/pedsfpsrv/api/SalesInvoice/getinvoiceprintstatus"
                headers = {
                    "Content-Type": "application/json",
                    "ApiKey": api_key
                }
                payload = {
                    "TransactionID": transaction_id or self.fs_transaction_id or self.name
                }

                response = requests.post(
                    status_url,
                    headers=headers,
                    json=payload,
                    timeout=10
                )
                response.raise_for_status()
                response_content = response.json().get('Content', {})
            except Exception as e:
                _logger.error("Failed to fetch FS info from printer: %s", str(e))
                raise UserError(_("Could not fetch fiscal information from printer: %s") % str(e))

        if response_content:
            update_vals = {
                'fs_number': response_content.get('FSInvoiceNumber', 'N/A'),
                'fs_timestamp': response_content.get('TimeStamp', fields.Datetime.now()),
                'fs_current_user': self.env.user.name,
                'fs_customer_name': self.partner_id.name or "Unknown",
                'fs_machine_id': response_content.get('FPMachineID', 'N/A'),
                'fs_ej_number': response_content.get('EJNumber', 'N/A'),
                'fs_transaction_id': transaction_id or self.fs_transaction_id,
            }
            self.write(update_vals)
            return True
        return False

    def action_print_to_pos(self):
        """Handle the Print to POS button action."""
        self.ensure_one()

        # Check if already printed
        if self.fs_number and self.fs_number != 'N/A':
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Already Printed'),
                    'message': _('This invoice has already been printed with FS Number: %s') % self.fs_number,
                    'type': 'warning',
                    'sticky': False
                }
            }

        # Ensure we have a transaction ID
        if not self.fs_transaction_id:
            self.fs_transaction_id = self._get_next_transaction_id()
            self.env.cr.commit()

        return {
            'type': 'ir.actions.client',
            'tag': 'fiscal_printer_print',
            'params': {
                'invoice_id': self.id,
                'transaction_id': self.fs_transaction_id
            }
        }

    def action_cancel_fiscal(self):
        """Handle the Cancel Fiscal Transaction button action."""
        self.ensure_one()

        if not self.fs_transaction_id:
            raise UserError(_("No fiscal transaction to cancel"))

        return {
            'type': 'ir.actions.client',
            'tag': 'fiscal_printer_cancel',
            'params': {
                'invoice_id': self.id,
                'transaction_id': self.fs_transaction_id
            }
        }

    def action_get_fs_info(self):
        """Handle the Get FS Info button action."""
        self.ensure_one()

        try:
            self._update_fs_fields(
                fetch_from_printer=True,
                transaction_id=self.fs_transaction_id or self.name
            )

            message_lines = [
                _("FS Number: %s") % (self.fs_number or 'N/A'),
                _("Transaction ID: %s") % (self.fs_transaction_id or self.name),
                _("Machine ID: %s") % (self.fs_machine_id or 'N/A'),
                _("EJ Number: %s") % (self.fs_ej_number or 'N/A'),
                _("Timestamp: %s") % (self.fs_timestamp or 'N/A'),
                _("Printed By: %s") % (self.fs_current_user or 'N/A')
            ]

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Fiscal Printer Information'),
                    'message': '\n'.join(message_lines),
                    'type': 'info',
                    'sticky': True
                }
            }

        except Exception as e:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Error'),
                    'message': _('Could not fetch fiscal information: %s') % str(e),
                    'type': 'danger',
                    'sticky': False
                }
            }