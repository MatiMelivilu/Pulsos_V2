import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from getnet_payments import PaymentController
from getnet_serial import POS, UncertainResult
from getnet_serial.protocol import sign_message, unwrap
from interfaz_pulsos_optoacoplada import App
from test_getnet_payments import SerialPOS


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'payments.sqlite3'
        self.deliver = Mock()
        self.controller = self.make_controller()
        self.ticket = self.controller.journal.reserve('/dev/POS', 2, 30000, 4)
        self.controller.journal.update(self.ticket, 'uncertain')
        self.attach(self.controller)

    def make_controller(self, **kwargs):
        controller = PaymentController('/dev/POS', 115200, self.path, self.deliver,
                                       poll_interval=0.01, **kwargs)
        self.addCleanup(controller.stop)
        return controller

    def attach(self, controller):
        controller.connected = True
        controller.pos = Mock()
        controller.pos.sale.return_value = self.refusal()
        controller.pos.cancel_sale.return_value = {'FunctionCode': 116, 'ResponseCode': 0}
        controller.pos.last_voucher.return_value = {
            'FunctionCode': 100, 'ResponseCode': 0, 'Ticket': 'PREVIOUS', 'Amount': 30000,
        }

    def refusal(self, **extra):
        return {'FunctionCode': 100, 'ResponseCode': 999, 'Ticket': self.ticket,
                'ResponseMessage': 'Existe una transacción sin consolidar', **extra}

    def sale(self, **extra):
        return {'FunctionCode': 100, 'ResponseCode': 0, 'Ticket': self.ticket,
                'Amount': 30000, 'OperationId': 42} | extra

    def sell(self, controller=None):
        (controller or self.controller).sell(1, 500, 1)

    def state(self, ticket):
        with self.controller.journal.connect() as db:
            return db.execute('SELECT state FROM payments WHERE ticket=?', (ticket,)).fetchone()[0]

    def test_startup_without_input_never_attempts_recovery(self):
        wire = SerialPOS()
        restarted = self.make_controller(
            pos_factory=lambda *args, **kwargs: POS('/dev/POS', transport=wire, **kwargs))
        restarted.start()
        self.wait_until_idle(restarted)
        self.assertEqual(self.state(self.ticket), 'uncertain')
        self.assertEqual({request['Command'] for request in wire.writes}, {106})
        self.deliver.assert_not_called()

    def wait_until_idle(self, controller):
        for _ in range(50):
            event = controller.events.get(timeout=2)
            if event['type'] == 'state' and event['connected'] and not event['busy']:
                return
        self.fail('El POS no volvió al estado disponible.')

    def test_input_reaches_real_serial_client_with_pending_record_after_restart(self):
        wire = SerialPOS()
        restarted = self.make_controller(
            pos_factory=lambda *args, **kwargs: POS('/dev/POS', transport=wire, **kwargs))
        restarted.start()
        self.wait_until_idle(restarted)
        self.assertTrue(restarted.submit_sale(3, 700, 2))
        self.wait_until_idle(restarted)
        self.assertTrue(restarted.ready())
        self.assertEqual(self.state(self.ticket), 'uncertain')
        self.assertEqual([r['Command'] for r in wire.writes if r['Command'] != 106], [100])
        self.deliver.assert_called_once_with(3, 2)

    def test_gpio_is_enabled_with_pending_record(self):
        app = Mock()
        app.pos_buttons = {}
        App.update_pos_state(app, {'connected': True, 'busy': False, 'blocked': {'ticket': self.ticket}})
        app.habilitar_botones.assert_called_once()

    def test_generic_rejection_never_starts_recovery(self):
        pos = self.controller.pos
        for message in ('Error de comunicación', 'No hay una transacción sin consolidar'):
            pos.sale.return_value = self.refusal() | {'Ticket': '', 'ResponseMessage': message}
            self.sell()
        self.assertTrue(self.controller.ready())
        self.assertEqual(self.state(self.ticket), 'uncertain')
        pos.cancel_sale.assert_not_called()
        pos.last_voucher.assert_not_called()
        pos.request.assert_not_called()

    def test_recovers_ticket_indicated_by_pos_instead_of_oldest_pending_payment(self):
        controller = self.controller
        other_ticket = controller.journal.reserve('/dev/POS', 2, 30000, 4)
        controller.pos.sale.return_value = self.refusal() | {'Ticket': other_ticket}
        controller.pos.last_voucher.return_value = self.sale(Ticket=other_ticket, ResponseCode=1006)
        self.sell()
        controller.pos.cancel_sale.assert_called_once_with(timeout=15)
        self.assertEqual(self.state(other_ticket), 'cancelled')
        self.assertEqual(self.state(self.ticket), 'uncertain')
        self.deliver.assert_not_called()

    def test_matching_approved_payment_is_voided_by_reported_operation_id(self):
        pos = self.controller.pos
        pos.sale.return_value = self.refusal(OperationId=42) | {'Ticket': ''}
        pos.last_voucher.return_value = self.sale()
        pos.request.return_value = {'FunctionCode': 102, 'ResponseCode': 0}
        self.sell()
        pos.cancel_sale.assert_not_called()
        pos.request.assert_called_once_with(102, OperationId=42, PrintOnPos=False, timeout=30)
        self.assertEqual(self.state(self.ticket), 'voided')
        self.deliver.assert_not_called()

    def test_reported_ticket_can_be_in_refusal_message(self):
        pos = self.controller.pos
        pos.sale.return_value = self.refusal() | {
            'Ticket': '', 'ResponseMessage': f'Venta pendiente de consolidar. Ticket: {self.ticket}',
        }
        pos.last_voucher.return_value = self.sale(ResponseCode=1006)
        self.sell()
        pos.cancel_sale.assert_called_once_with(timeout=15)
        self.assertEqual(self.state(self.ticket), 'cancelled')

    def test_approval_without_ticket_does_not_deliver_for_a_new_sale(self):
        self.controller.pos.sale.return_value = self.sale(Ticket='', Amount=500)
        with self.assertRaises(UncertainResult):
            self.sell()
        self.deliver.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'uncertain')

    def test_missing_or_mismatched_reference_does_not_trigger_cancellation_or_void(self):
        pos = self.controller.pos
        for refusal in (self.refusal() | {'Ticket': ''}, self.refusal() | {'Ticket': 'UNKNOWN'},
                        self.refusal(OperationId=43)):
            with self.subTest(refusal=refusal):
                pos.sale.return_value = refusal
                pos.last_voucher.return_value = self.sale()
                self.sell()
                pos.cancel_sale.assert_not_called()
                pos.request.assert_not_called()
                self.assertEqual(self.state(self.ticket), 'uncertain')

    def test_cancel_ack_and_another_voucher_do_not_prove_no_charge(self):
        pos = self.controller.pos
        self.sell()
        self.assertTrue(self.controller.ready())
        self.assertEqual(self.state(self.ticket), 'uncertain')
        pos.request.assert_not_called()
        self.deliver.assert_not_called()

    def test_no_active_sale_remains_pending_for_review_and_inputs_are_available(self):
        pos = self.controller.pos
        pos.cancel_sale.return_value = {'FunctionCode': 116, 'ResponseCode': 999,
                                        'ResponseMessage': 'Rechazado. No hay venta en curso'}
        self.sell()
        self.assertEqual(self.state(self.ticket), 'uncertain')
        self.assertTrue(self.controller.ready())
        pos.request.assert_not_called()

    def test_wrong_voucher_amount_cannot_void(self):
        pos = self.controller.pos
        pos.last_voucher.return_value = self.sale(Amount=30001)
        self.sell()
        pos.request.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'uncertain')

    def test_void_timeout_is_not_repeated_after_restart(self):
        controller = self.controller
        controller.pos.last_voucher.return_value = self.sale()
        controller.pos.request.side_effect = UncertainResult('Timeout anulando')
        self.sell()
        self.assertEqual(controller.journal.recovery_action(self.ticket, 'void')['state'], 'uncertain')
        restarted = self.make_controller()
        self.attach(restarted)
        restarted.pos.last_voucher.return_value = self.sale()
        self.sell(restarted)
        restarted.pos.request.assert_not_called()
        restarted.pos.cancel_sale.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'uncertain')
        restarted.pos.last_voucher.return_value = self.sale(FunctionCode=102)
        self.sell(restarted)
        self.assertEqual(self.state(self.ticket), 'voided')
        self.deliver.assert_not_called()

    def test_ambiguous_cancel_is_not_repeated_after_restart(self):
        self.controller.pos.cancel_sale.side_effect = UncertainResult('USB perdido')
        self.sell()
        restarted = self.make_controller()
        self.attach(restarted)
        restarted.pos.last_voucher.return_value = self.sale(ResponseCode=1)
        self.sell(restarted)
        restarted.pos.cancel_sale.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'cancelled')

    def test_confirmed_void_is_reused_if_journal_finalization_was_interrupted(self):
        journal = self.controller.journal
        journal.begin_recovery_action(self.ticket, 'void', {'OperationId': 42})
        journal.finish_recovery_action(self.ticket, 'void', 'confirmed', {'FunctionCode': 102, 'ResponseCode': 0})
        self.sell()
        self.controller.pos.request.assert_not_called()
        self.controller.pos.cancel_sale.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'voided')

    def test_partial_product_delivery_is_not_automatically_cancelled(self):
        self.controller.journal.update(self.ticket, 'pulses_failed')
        self.sell()
        self.controller.pos.cancel_sale.assert_not_called()
        self.controller.pos.request.assert_not_called()
        self.assertEqual(self.state(self.ticket), 'pulses_failed')

    def test_real_serial_client_recovers_only_after_refusal_and_next_press_can_sell(self):
        refusal = self.refusal() | {'FunctionCode': 0, 'ResponseCode': 0}
        cancelled = self.sale(ResponseCode=1006)

        class RefusalWire(SerialPOS):
            def write(self, data):
                request = unwrap(json.loads(data))
                if request.get('Command') == 100 and not self.sales_started:
                    self.sales_started = True
                    self.writes.append(request)
                    self.buffer.extend(sign_message(refusal))
                    return len(data)
                if request.get('Command') == 116:
                    self.writes.append(request)
                    self.buffer.extend(sign_message(cancelled))
                    self.buffer.extend(sign_message({'FunctionCode': 116, 'ResponseCode': 0}))
                    return len(data)
                return super().write(data)

        wire = RefusalWire()
        wire.sales_started = False
        restarted = self.make_controller(
            pos_factory=lambda *args, **kwargs: POS('/dev/POS', transport=wire, **kwargs))
        restarted.start()
        self.wait_until_idle(restarted)
        self.assertTrue(restarted.submit_sale(1, 500, 1))
        self.wait_until_idle(restarted)
        self.assertEqual(self.state(self.ticket), 'cancelled')
        self.assertEqual([r['Command'] for r in wire.writes if r['Command'] != 106], [100, 116])
        self.deliver.assert_not_called()
        self.assertTrue(restarted.submit_sale(2, 500, 4))
        self.wait_until_idle(restarted)
        self.deliver.assert_called_once_with(2, 4)


if __name__ == '__main__':
    unittest.main()
