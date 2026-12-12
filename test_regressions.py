"""Offline regressions: temporary SQLite databases and mocked external services."""
import asyncio
import importlib
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backup import check_database
from database import Database, SCHEMA_VERSION
from rentals import RentalOrders


class RentalRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_temp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {
            'DATA_DIR': cls.app_temp.name, 'BOT_TOKEN': '123456:offline_test_token',
            'ADMIN_ID': '1001', 'PAYMENTS_ENABLED': 'false',
            'CATALOG_API_TOKEN': '', 'CATALOG_API_BASE_URL': '',
        }):
            cls.app = importlib.import_module('main')

    @classmethod
    def tearDownClass(cls):
        cls.app.db.close()
        cls.app.handler.close()
        cls.app_temp.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / 'test.sqlite3')
        self.user = SimpleNamespace(id=1001, username='test', first_name='Test', last_name='')
        self.db.upsert_user(self.user)
        self.orders = RentalOrders(self.db)
        self.patches = [patch.object(self.app, 'db', self.db), patch.object(self.app, 'rental_orders', self.orders)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.db.close()
        self.temp.cleanup()

    def order(self, name='nft', status='quoted', end=None):
        oid = self.orders.create_quote(
            user_id=1001, category='numbers', nft_address=name, nft_name=name,
            duration_seconds=86400, price_per_day='1', amount_nano=1,
            stars_amount=1, markup_percent=20, transaction={}, valid_until=int(time.time())+300,
        )
        self.db.execute('UPDATE rental_orders SET status=?,end_time=?,charge_id=? WHERE order_id=?',
                        (status, end, 'charge-'+oid if status != 'quoted' else None, oid))
        return oid

    def test_provider_total_without_extra_reserve(self):
        from rentals import stars_price
        from config import load_settings
        self.assertEqual(stars_price(124990000, 0, '90.90909090909090909090909091', 20), 14)
        with patch.dict(os.environ, {
            'PAYMENTS_ENABLED': 'true', 'GAS_RESERVE_NANO': '0',
            'STARS_PER_TON': '90.90909090909090909090909091',
            'CATALOG_API_TOKEN': 'offline', 'TON_WALLET_MNEMONIC': 'offline',
            'TON_WALLET_ADDRESS': 'offline', 'ADMIN_ID': '1', 'CATALOG_API_BASE_URL': 'https://catalog.invalid',
        }):
            self.assertEqual(load_settings().gas_reserve_nano, 0)

    def test_backup_current_schema_and_future_rejection(self):
        path = self.db.create_backup(Path(self.temp.name)/'backups')
        check_database(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(f'PRAGMA user_version={SCHEMA_VERSION + 1}')
        with self.assertRaises(RuntimeError):
            check_database(path)

    def test_active_rental_survives_more_than_twenty_new_quotes(self):
        oid = self.order('active', 'active', int(time.time())+3600)
        self.db.execute("UPDATE rental_orders SET created_at='2020-01-01' WHERE order_id=?", (oid,))
        for n in range(25):
            self.order(str(n))
        self.assertNotIn(oid, [r['order_id'] for r in self.orders.user_orders(1001)])
        self.assertEqual([r['order_id'] for r in self.orders.active_user_orders(1001)], [oid])

    def test_hourly_digest_is_not_treated_as_outage(self):
        self.db.set_setting('notification_interval_minutes', '60')
        self.db.set_setting('catalog_initialized', '1')
        self.db.set_setting('last_catalog_sync', (datetime.now(timezone.utc)-timedelta(minutes=61)).isoformat())
        api = SimpleNamespace(available=AsyncMock(return_value=([{'nft_address':'new','nft_name':'new','price_per_day':'1'}], None)))
        digest = AsyncMock()
        with patch.object(self.app, 'SETTINGS', SimpleNamespace(catalog_api_token='fake', notification_interval_seconds=900)), patch.object(self.app, 'catalog_api', api), patch.object(self.app, 'deliver_offer_digest', digest):
            asyncio.run(self.app.sync_new_offers())
        digest.assert_awaited_once()

    def test_expiry_notifications_deduplicated_and_status_completed(self):
        oid = self.order('ended', 'active', int(time.time())-10)
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(self.app, 'bot', bot):
            asyncio.run(self.app.notify_rental_expirations())
            asyncio.run(self.app.notify_rental_expirations())
        bot.send_message.assert_awaited_once()
        self.assertEqual(self.orders.get(oid)['status'], 'completed')

    def test_expiry_preferences_respected(self):
        self.order('soon', 'active', int(time.time())+3600)
        self.db.toggle_notification(1001, 'rentals')
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(self.app, 'bot', bot):
            asyncio.run(self.app.notify_rental_expirations())
        bot.send_message.assert_not_awaited()

    def test_old_card_cannot_quote_during_maintenance(self):
        item_id = self.db.save_catalog_item('numbers', {'nft_address':'x', 'nft_name':'x'})
        self.db.set_setting('maintenance_manual', '1')
        api = SimpleNamespace(rent_quote=AsyncMock())
        message = SimpleNamespace(answer=AsyncMock())
        with patch.object(self.app, 'catalog_api', api):
            asyncio.run(self.app.send_rental_quote(message, 1001, item_id, 1))
        api.rent_quote.assert_not_awaited()
        message.answer.assert_awaited_once()

    def test_empty_search_keeps_next_page(self):
        self.db.set_state(1001, {'mode':'catalog', 'category':'numbers', 'search':'missing'})
        message = SimpleNamespace(chat=SimpleNamespace(id=1001), answer=AsyncMock(return_value=SimpleNamespace(message_id=42,chat=SimpleNamespace(id=1001))))
        with patch.object(self.app, 'catalog_is_closed', return_value=False), patch.object(self.app, 'fetch_catalog', AsyncMock(return_value=([], 'next'))):
            asyncio.run(self.app.show_catalog(message, 1001))
        markup = message.answer.call_args.kwargs['reply_markup']
        self.assertIn('catalog_next', [b.callback_data for row in markup.inline_keyboard for b in row])

    def test_manual_confirmation_uses_api_expiry(self):
        oid = self.order('review', 'needs_review')
        end = int(time.time())+3600
        api = SimpleNamespace(my_rented=AsyncMock(return_value=[{'nft_address':'review','end_time':end}]))
        message = SimpleNamespace(from_user=self.user, text='/confirmrent '+oid, answer=AsyncMock())
        with patch.object(self.app, 'catalog_api', api), patch.object(self.app, 'send_order_notification', AsyncMock()):
            asyncio.run(self.app.command_confirm_rental(message))
        self.assertEqual(self.orders.get(oid)['status'], 'active')
        self.assertEqual(self.orders.get(oid)['end_time'], end)

    def test_manual_confirmation_requires_api_rental(self):
        oid = self.order('review', 'needs_review')
        message = SimpleNamespace(from_user=self.user, text='/confirmrent '+oid, answer=AsyncMock())
        with patch.object(self.app, 'catalog_api', SimpleNamespace(my_rented=AsyncMock(return_value=[]))):
            asyncio.run(self.app.command_confirm_rental(message))
        self.assertEqual(self.orders.get(oid)['status'], 'needs_review')

    def test_fragment_order_rejects_other_user_and_expired_rental(self):
        oid = self.order('username', 'active', int(time.time())+3600)
        self.db.execute("UPDATE rental_orders SET category='usernames' WHERE order_id=?", (oid,))
        self.assertIsNotNone(self.app.usable_fragment_order(oid, 1001))
        self.assertIsNone(self.app.usable_fragment_order(oid, 9999))
        self.db.execute('UPDATE rental_orders SET end_time=? WHERE order_id=?', (int(time.time())-1, oid))
        self.assertIsNone(self.app.usable_fragment_order(oid, 1001))

    def test_fragment_request_validation(self):
        import json
        from urllib.parse import urlencode
        from catalog_api import validate_fragment_connection
        def link(manifest):
            return 'tc://?' + urlencode({'v':'2', 'id':'a'*64, 'r':json.dumps({
                'manifestUrl':manifest, 'items':[{'name':'ton_addr'}]})})
        good = link('https://fragment.com/tonconnect-manifest.json')
        self.assertEqual(validate_fragment_connection(good), good)
        for bad in ('https://fragment.com', link('https://fragment.com.attacker.test/manifest.json'), link('http://127.0.0.1/')):
            with self.assertRaises(ValueError):
                validate_fragment_connection(bad)

    def test_fragment_connect_submits_only_owned_nft(self):
        import json
        from urllib.parse import urlencode
        oid = self.order('username', 'active', int(time.time())+3600)
        self.db.execute("UPDATE rental_orders SET category='usernames' WHERE order_id=?", (oid,))
        url = 'tc://?' + urlencode({'v':'2','id':'a'*64,'r':json.dumps({
            'manifestUrl':'https://fragment.com/tonconnect-manifest.json','items':[{'name':'ton_addr'}]})})
        api = SimpleNamespace(my_rented=AsyncMock(return_value=[{'nft_address':'username'}]), connect_fragment=AsyncMock(return_value={'ok':True}))
        msg = SimpleNamespace(chat=SimpleNamespace(type='private',id=1001),text=url,answer=AsyncMock())
        with patch.object(self.app, 'catalog_api', api):
            asyncio.run(self.app.connect_user_fragment(msg,1001,oid))
        api.connect_fragment.assert_awaited_once_with('username',url)
        self.assertEqual(self.db.get_state(1001), {})

    def test_fragment_guide_publishes_pair_after_second_photo(self):
        import json
        self.db.set_setting('fragment_guide_photos', json.dumps(['old1', 'old2']))
        self.db.set_state(1001, {'mode':'fragment_guide_upload', 'photos':[]})
        msg = SimpleNamespace(from_user=self.user, chat=SimpleNamespace(type='private'),
                              media_group_id=None, photo=[SimpleNamespace(file_id='new1')], answer=AsyncMock())
        asyncio.run(self.app.handle_photo_state(msg))
        self.assertEqual(json.loads(self.db.get_setting('fragment_guide_photos')), ['old1','old2'])
        msg.photo = [SimpleNamespace(file_id='new2')]
        asyncio.run(self.app.handle_photo_state(msg))
        self.assertEqual(json.loads(self.db.get_setting('fragment_guide_photos')), ['new1','new2'])
        self.assertEqual(self.db.get_state(1001), {})
        preview = SimpleNamespace(answer_photo=AsyncMock())
        asyncio.run(self.app.send_fragment_guide_images(preview))
        self.assertEqual([c.args[0] for c in preview.answer_photo.call_args_list], ['new1','new2'])

    def test_fragment_guide_upload_denies_non_admin(self):
        msg = SimpleNamespace(from_user=SimpleNamespace(id=9999), answer=AsyncMock())
        asyncio.run(self.app.command_set_fragment_guide(msg))
        self.assertEqual(self.db.get_state(1001), {})
        self.assertEqual(self.db.get_setting('fragment_guide_photos'), '')
        msg.answer.assert_awaited_once()

    def test_catalog_sends_one_card_then_edits_and_loads_next_page(self):
        self.db.set_state(1001, {'mode':'catalog', 'category':'gifts'})
        def gift(n):
            return {'nft_address':str(n),'nft_name':f'Nail Bracelet #{n}',
                    'attributes':[], 'min_duration':86400,'max_duration':259200,'price_per_day':'70000000'}
        page1 = [gift(n) for n in range(1,11)]
        message = SimpleNamespace(chat=SimpleNamespace(id=1001),message_id=42,
            answer=AsyncMock(return_value=SimpleNamespace(message_id=42,chat=SimpleNamespace(id=1001))))
        api = AsyncMock(side_effect=[(page1,'next'),([gift(11)],None)])
        bot = SimpleNamespace(edit_message_text=AsyncMock())
        with patch.object(self.app, 'catalog_is_closed', return_value=False), patch.object(self.app, 'fetch_catalog', api), patch.object(self.app,'bot',bot):
            asyncio.run(self.app.show_catalog(message,1001))
            message.answer.assert_awaited_once()
            preview=message.answer.call_args.kwargs['link_preview_options']
            self.assertEqual(preview.url,'https://t.me/nft/NailBracelet-1')
            token=self.db.get_state(1001)['catalog_token']
            cb=SimpleNamespace(from_user=self.user,message=message,data=f'cnav:{token}:1',answer=AsyncMock())
            asyncio.run(self.app.callback_catalog_card(cb))
            self.assertIn('Nail Bracelet #2',bot.edit_message_text.call_args.kwargs['text'])
            self.assertEqual(api.await_count,1)
            cb.data=f'cnav:{token}:10'
            asyncio.run(self.app.callback_catalog_card(cb))
            self.assertIn('Nail Bracelet #11',bot.edit_message_text.call_args.kwargs['text'])
            self.assertEqual(api.await_count,2)
            cb.data=f'cnav:{token}:0'
            asyncio.run(self.app.callback_catalog_card(cb))
            self.assertIn('Nail Bracelet #1',bot.edit_message_text.call_args.kwargs['text'])
            message.answer.assert_awaited_once()
            self.assertEqual(self.db.get_state(1001)['catalog_message_id'],42)

    def test_gifts_have_own_assignment_instructions(self):
        oid = self.order('gift', 'active', int(time.time())+3600)
        self.db.execute("UPDATE rental_orders SET category='gifts' WHERE order_id=?", (oid,))
        self.assertIsNotNone(self.app.usable_fragment_order(oid, 1001))
        text = self.app.fragment_assignment_steps('gifts')
        self.assertIn('Display in', text)
        self.assertNotIn('Usernames', text)

    def test_duration_buttons_obey_minimum_for_numbers(self):
        keys = self.app.duration_keyboard(7, 34, 40).inline_keyboard
        values = [int(b.callback_data.split(':')[-1]) for row in keys for b in row if b.callback_data.startswith('rentdays:')]
        self.assertEqual(values, [34])

    def extension(self, parent_id):
        parent = self.orders.get(parent_id)
        return self.orders.create_quote(
            user_id=1001,category='numbers',nft_address=parent['nft_address'],nft_name=parent['nft_name'],
            duration_seconds=172800,price_per_day='1',amount_nano=1,stars_amount=1,markup_percent=20,
            transaction={},valid_until=int(time.time())+300,parent_order_id=parent_id,previous_end_time=parent['end_time'])

    def test_extension_is_paid_separately_and_updates_parent_once(self):
        end = int(time.time())+3600
        parent = self.order('extendable', 'active', end)
        child = self.extension(parent)
        from rentals import NFTBusyError
        with self.assertRaises(NFTBusyError):
            self.extension(parent)
        self.orders.transition(child,'quoted','sending')
        self.assertFalse(self.orders.activate(child,end))
        self.assertTrue(self.orders.activate(child,end+86400))
        self.assertEqual(self.orders.get(parent)['end_time'],end+86400)
        self.assertEqual(self.orders.get(child)['status'],'completed')
        self.assertFalse(self.orders.activate(child,end+172800))
        self.assertEqual(len(self.orders.active_user_orders(1001)),1)
        self.assertEqual(self.db.scalar('SELECT COUNT(*) FROM rental_admin_logs'), 1)
        self.assertEqual(self.db.scalar('SELECT order_id FROM rental_admin_logs'), child)

    def test_late_payment_goes_to_refund_even_when_nft_quoted_again(self):
        old = self.order('same')
        self.orders.transition(old,'quoted','expired')
        self.order('same')
        result = self.orders.capture_payment(order_id=old,user_id=1001,stars=1,charge_id='late-charge')
        self.assertEqual(result,'expired')
        self.assertEqual(self.orders.get(old)['status'],'refund_pending')

    def test_checkout_reserves_balance_for_only_one_customer_order(self):
        from dataclasses import replace
        one,two = self.order('one'),self.order('two')
        for oid in (one,two):
            self.orders.mark_pending_payment(oid,1)
        queries = [SimpleNamespace(invoice_payload='rent:'+oid,currency='XTR',from_user=self.user,total_amount=1,answer=AsyncMock()) for oid in (one,two)]
        async def run():
            with patch.object(self.app,'checkout_lock',asyncio.Lock()):
                await asyncio.gather(*(self.app.pre_checkout_rental(q) for q in queries))
        with patch.object(self.app,'SETTINGS',replace(self.app.SETTINGS,payments_enabled=True,gas_reserve_nano=1)), patch.object(self.app,'catalog_is_closed',return_value=False), patch.object(self.app,'ton_sender',SimpleNamespace(balance_nano=AsyncMock(return_value=2))):
            asyncio.run(run())
        self.assertEqual(sorted(q.answer.call_args.kwargs['ok'] for q in queries),[False,True])
        self.assertEqual(self.orders.reserved_ton(gas_nano=1),2)

    def test_fulfillment_is_serial(self):
        live=0
        highest=0
        async def process(_):
            nonlocal live,highest
            live+=1;highest=max(highest,live)
            await asyncio.sleep(0.01)
            live-=1
        async def run():
            with patch.object(self.app,'fulfillment_lock',asyncio.Lock()), patch.object(self.app,'_process_paid_rental',process):
                await asyncio.gather(self.app.process_paid_rental('one'),self.app.process_paid_rental('two'))
        asyncio.run(run())
        self.assertEqual(highest,1)

    def test_reconcile_requires_wallet_confirmation_and_preserves_receipt(self):
        from dataclasses import replace
        oid=self.order('reviewed','needs_review')
        self.orders.transition(oid,'needs_review','needs_review',send_message_hash='a'*64)
        api=SimpleNamespace(my_rented=AsyncMock(return_value=[{'nft_address':'reviewed','end_time':int(time.time())+3600}]))
        sender=SimpleNamespace(message_receipt=AsyncMock(return_value=None))
        with patch.object(self.app,'SETTINGS',replace(self.app.SETTINGS,catalog_api_token='fake')), patch.object(self.app,'catalog_api',api), patch.object(self.app,'ton_sender',sender), patch.object(self.app,'send_order_notification',AsyncMock()), patch.object(self.app,'fulfillment_lock',asyncio.Lock()):
            asyncio.run(self.app.reconcile_rental_orders())
            self.assertEqual(self.orders.get(oid)['status'],'needs_review')
            sender.message_receipt.return_value={'wallet_fee_nano':5,'wallet_sent_nano':10}
            asyncio.run(self.app.reconcile_rental_orders())
        self.assertEqual(self.orders.get(oid)['status'],'active')
        self.assertEqual(self.orders.get(oid)['wallet_fee_nano'],5)
        self.assertEqual(self.orders.get(oid)['wallet_confirmed'],1)

    def test_refund_migration_preserves_existing_statuses(self):
        path = Path(self.temp.name)/'migration.sqlite3'
        old = Database(path)
        old.upsert_user(self.user)
        orders = RentalOrders(old)
        oid = orders.create_quote(user_id=1001,category='gifts',nft_address='migration',nft_name='migration',duration_seconds=86400,price_per_day='1',amount_nano=1,stars_amount=1,markup_percent=20,transaction={},valid_until=int(time.time())+300)
        old.execute("UPDATE rental_orders SET status='refunded' WHERE order_id=?",(oid,))
        # turn the fresh database into a genuine v3 one: undo what migrations v4..v8 added
        old.execute('DROP TABLE rental_admin_logs')                       # v8
        old.execute('DROP INDEX idx_rental_ton_memo')                     # v7
        for col in ('payment_method','ton_price_nano','ton_invoice_memo','ton_invoice_url',
                    'ton_invoice_expires_at','ton_received_nano','ton_payment_tx_hash','ton_payment_status'):
            old.execute(f'ALTER TABLE rental_orders DROP COLUMN {col}')
        old.execute('DROP TABLE star_sales')                              # v5, v6
        old.execute('ALTER TABLE rental_orders DROP COLUMN refund_status') # v4
        old.execute('PRAGMA user_version=3')
        old.close()
        migrated = Database(path)
        try:
            row = RentalOrders(migrated).get(oid)
            self.assertEqual(row['status'],'refunded')
            self.assertEqual(row['refund_status'],'refunded')
            self.assertEqual(migrated.scalar('PRAGMA user_version'),SCHEMA_VERSION)
        finally:
            migrated.close()

    def test_finances_counts_refund_of_still_active_rental(self):
        oid = self.order('finance-refund','active',int(time.time())+3600)
        self.db.execute("UPDATE rental_orders SET refund_status='refunded',paid_stars=17 WHERE order_id=?",(oid,))
        message = SimpleNamespace(from_user=self.user,answer=AsyncMock())
        with patch.object(self.app,'ton_sender',SimpleNamespace(balance_nano=AsyncMock(return_value=1))), patch.object(self.app,'bot',SimpleNamespace(get_my_star_balance=AsyncMock(return_value=SimpleNamespace(amount=0)))):
            asyncio.run(self.app.command_finances(message))
        self.assertIn('Возвращено: 17 Stars',message.answer.call_args.args[0])

    def test_owner_refund_preserves_active_rental_and_is_idempotent(self):
        oid = self.order('active-refund', 'active', int(time.time())+3600)
        bot = SimpleNamespace(refund_star_payment=AsyncMock(return_value=True))
        with patch.object(self.app,'bot',bot), patch.object(self.app,'send_order_notification',AsyncMock()):
            self.assertTrue(asyncio.run(self.app.refund_rental_order(oid,'owner',owner_override=True)))
            self.assertTrue(asyncio.run(self.app.refund_rental_order(oid,'owner',owner_override=True)))
        bot.refund_star_payment.assert_awaited_once()
        row = self.orders.get(oid)
        self.assertEqual(row['status'],'active')
        self.assertEqual(row['refund_status'],'refunded')
        self.assertEqual(self.orders.active_user_orders(1001)[0]['order_id'],oid)

    def test_failed_owner_refund_can_retry_after_rental_expires(self):
        oid = self.order('retry-refund','active',int(time.time())+3600)
        bot = SimpleNamespace(refund_star_payment=AsyncMock(side_effect=[RuntimeError('offline'),True]))
        with patch.object(self.app,'bot',bot), patch.object(self.app,'send_order_notification',AsyncMock()), patch.object(self.app,'alert_admin_review',AsyncMock()):
            self.assertFalse(asyncio.run(self.app.refund_rental_order(oid,'owner',owner_override=True)))
            self.assertEqual(self.orders.get(oid)['refund_status'],'pending')
            self.assertEqual(self.orders.get(oid)['status'],'active')
            self.orders.transition(oid,'active','completed')
            self.assertTrue(asyncio.run(self.app.refund_rental_order(oid,'owner',owner_override=True)))
        self.assertEqual(self.orders.get(oid)['status'],'completed')
        self.assertEqual(self.orders.get(oid)['refund_status'],'refunded')

    def test_automatic_refund_does_not_refund_active_rental(self):
        oid = self.order('auto-active','active',int(time.time())+3600)
        bot = SimpleNamespace(refund_star_payment=AsyncMock(return_value=True))
        with patch.object(self.app,'bot',bot):
            self.assertFalse(asyncio.run(self.app.refund_rental_order(oid,'automatic')))
        bot.refund_star_payment.assert_not_awaited()

    def test_owner_refund_stops_unfulfilled_paid_order(self):
        oid = self.order('paid-refund','paid')
        bot = SimpleNamespace(refund_star_payment=AsyncMock(return_value=True))
        with patch.object(self.app,'bot',bot), patch.object(self.app,'send_order_notification',AsyncMock()):
            self.assertTrue(asyncio.run(self.app.refund_rental_order(oid,'owner',owner_override=True)))
        self.assertEqual(self.orders.get(oid)['status'],'refunded')

    def test_refund_requires_payment_and_admin_confirmation(self):
        unpaid = self.order('unpaid-refund')
        oid = self.order('confirm-refund','active',int(time.time())+3600)
        message = SimpleNamespace(text='/refund '+oid, from_user=self.user, chat=SimpleNamespace(type='private',id=1001), answer=AsyncMock())
        bot = SimpleNamespace(refund_star_payment=AsyncMock(return_value=True))
        with patch.object(self.app,'bot',bot), patch.object(self.app,'send_order_notification',AsyncMock()), patch.object(self.app,'fulfillment_lock',asyncio.Lock()):
            asyncio.run(self.app.command_refund(message))
            bot.refund_star_payment.assert_not_awaited()
            self.assertIn('Вернуть Stars',message.answer.call_args.args[0])
            callback=SimpleNamespace(data='refund_confirm:'+oid,from_user=SimpleNamespace(id=999),message=message,answer=AsyncMock())
            asyncio.run(self.app.callback_refund_confirm(callback))
            bot.refund_star_payment.assert_not_awaited()
            callback.from_user=self.user
            asyncio.run(self.app.callback_refund_confirm(callback))
            asyncio.run(self.app.callback_refund_confirm(callback))
            bot.refund_star_payment.assert_awaited_once()
            self.assertFalse(asyncio.run(self.app.refund_rental_order(unpaid,'owner',owner_override=True)))

    def test_stars_sale_price_and_durable_order(self):
        from stars_sales import StarSales, sale_price_nano, invoice_amount, clean_username
        self.assertEqual(clean_username('@Alice_1'),'Alice_1')
        cost = 611184000
        price = sale_price_nano(cost,20)
        self.assertGreater(price,cost)
        self.assertEqual(price % 10,0)
        self.assertGreaterEqual(float(invoice_amount(price)), cost / 1e9 * 1.2)   # direct TON, no provider fee
        sales = StarSales(self.db)
        oid = sales.create(1001,'Alice_1','Alice',50,cost,price)
        self.assertEqual(sales.get(oid)['status'],'creating')
        self.assertEqual(sales.get(oid)['recipient_name'],'Alice')
        with self.assertRaises(ValueError):
            sales.create(1001,'Alice_1','Alice',50,cost,price)
        self.assertTrue(sales.transition(oid,'creating','invoice_pending',invoice_uuid='uuid'))
        self.assertFalse(sales.transition(oid,'creating','paid'))
        self.assertEqual(sales.reserved_nano(),cost)

    def test_paid_stars_sale_is_sent_once_after_authenticated_payment(self):
        from dataclasses import replace
        from stars_sales import StarSales, sale_price_nano, invoice_amount
        sales=StarSales(self.db)
        cost=611184000
        price=sale_price_nano(cost,20)
        oid=sales.create(1001,'Alice_1','Alice',50,cost,price)
        sales.transition(oid,'creating','invoice_pending',invoice_uuid='memo-1',invoice_expires_at=int(time.time())+600)
        async def send(_,on_prepared,on_confirmed):
            self.assertTrue(on_prepared('hash'))
            on_confirmed({'wallet_fee_nano':1,'wallet_sent_nano':cost})
            return 'hash'
        sender=SimpleNamespace(validate_transaction=lambda _:None,balance_nano=AsyncMock(return_value=10**10),
                               send_transaction=AsyncMock(side_effect=send),
                               incoming_payment=AsyncMock(return_value={'amount_nano':price,'tx_hashes':['in-1']}))
        api=SimpleNamespace(stars_price=AsyncMock(return_value=cost),
                            stars_recipient=AsyncMock(return_value={'name':'Alice'}),
                            buy_stars=AsyncMock(return_value={'validUntil':int(time.time())+300,
                               'messages':[{'address':'dummy','amount':str(cost)}]}))
        with patch.object(self.app,'star_sales',sales), \
             patch.object(self.app,'ton_sender',sender),patch.object(self.app,'catalog_api',api), \
             patch.object(self.app,'SETTINGS',replace(self.app.SETTINGS,stars_sales_enabled=True)), \
             patch.object(self.app,'notify_star_sale',AsyncMock()), \
             patch.object(self.app,'fulfillment_lock',asyncio.Lock()):
            asyncio.run(self.app.reconcile_star_sales(oid))
            asyncio.run(self.app.reconcile_star_sales(oid))
        self.assertEqual(sales.get(oid)['status'],'completed')
        self.assertEqual(sales.get(oid)['send_message_hash'],'hash')
        sender.send_transaction.assert_awaited_once()

    def test_keyless_clients_share_request_limiter(self):
        from ton_sender import TonSender
        sender = TonSender(mnemonic='', expected_address='')
        first, second = sender._client(), sender._client()
        self.assertIsNotNone(first.provider.limiter)
        self.assertIs(first.provider.limiter, second.provider.limiter)

    def test_preparation_retries_temporary_provider_errors_only(self):
        from ton_sender import TonSender
        from tonutils.exceptions import ProviderResponseError
        sender = TonSender(mnemonic='', expected_address='')
        for code in (429, 503, 401):
            with self.subTest(code=code):
                wallet = SimpleNamespace(build_external_message=AsyncMock(side_effect=[
                    ProviderResponseError(code=code, message='offline', endpoint='offline'), 'prepared']))
                with patch.object(sender,'validate_transaction'), patch('ton_sender.asyncio.sleep',AsyncMock()):
                    if code == 401:
                        with self.assertRaises(ProviderResponseError):
                            asyncio.run(sender._prepare_message(wallet, [], None, {}))
                        self.assertEqual(wallet.build_external_message.call_count,1)
                    else:
                        self.assertEqual(asyncio.run(sender._prepare_message(wallet, [], None, {})), 'prepared')
                        self.assertEqual(wallet.build_external_message.call_count,2)

    def test_send_timeout_is_distinct_from_preparation_failure(self):
        from ton_sender import TonSender, TonSenderError, TonPreparationError
        addr = SimpleNamespace(to_str=lambda **_: 'same')
        for preparation in (True, False):
            with self.subTest(preparation=preparation):
                client = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), send_message=AsyncMock(side_effect=TimeoutError()))
                wallet = SimpleNamespace(address=addr, build_external_message=AsyncMock(
                    side_effect=TimeoutError() if preparation else None,
                    return_value=SimpleNamespace(normalized_hash='hash', as_hex='serialized')))
                cls = SimpleNamespace(from_mnemonic=lambda *_: (wallet,None,None,None))
                sender = TonSender(mnemonic='', expected_address='same')
                with patch.object(sender,'validate_transaction'), patch.object(sender,'validate_wallet',AsyncMock()), patch.object(sender,'_sdk',return_value=(lambda _:addr,None,cls,lambda **kw:kw)), patch.object(sender,'_client',return_value=client):
                    with self.assertRaises(TonSenderError) as caught:
                        asyncio.run(sender.send_transaction({'validUntil':int(time.time())+300,'messages':[]}))
                self.assertEqual(isinstance(caught.exception, TonPreparationError), preparation)
                self.assertEqual(client.send_message.call_count, 0 if preparation else 1)

    def test_prepared_hash_persisted_before_network_send(self):
        from ton_sender import TonSender
        events=[]
        addr=SimpleNamespace(to_str=lambda **_: 'same-address')
        client=SimpleNamespace(connect=AsyncMock(),close=AsyncMock())
        async def send(_):
            events.append('send')
        client.send_message=send
        wallet=SimpleNamespace(address=addr,build_external_message=AsyncMock(return_value=SimpleNamespace(normalized_hash='hash',as_hex='serialized')))
        cls=SimpleNamespace(from_mnemonic=lambda *_:(wallet,None,None,None))
        sender=TonSender(mnemonic='',expected_address='same-address')
        def prepared(_):
            events.append('persist')
            return True
        with patch.object(sender,'validate_transaction'), patch.object(sender,'validate_wallet',AsyncMock()), patch.object(sender,'_sdk',return_value=(lambda _:addr,None,cls,lambda **kw:kw)), patch.object(sender,'_client',return_value=client), patch.object(sender,'message_receipt',AsyncMock(return_value={'wallet_fee_nano':1,'wallet_sent_nano':2})):
            result=asyncio.run(sender.send_transaction({'validUntil':int(time.time())+300,'messages':[{'address':'same-address','amount':'2'}]},on_prepared=prepared))
        self.assertEqual(result,'hash')
        self.assertEqual(events,['persist','send'])



    def test_admin_log_activation_is_durable_and_sent_once(self):
        oid = self.order(name='<Gift>', status='sending')
        self.assertTrue(self.orders.activate(oid, int(time.time()) + 86400))
        self.assertFalse(self.orders.activate(oid, int(time.time()) + 86400))
        self.assertEqual(self.db.scalar('SELECT COUNT(*) FROM rental_admin_logs'), 1)
        # Persistence survives reopening the database.
        reopened = Database(self.db.path)
        self.assertEqual(reopened.scalar('SELECT COUNT(*) FROM rental_admin_logs'), 1)
        reopened.close()
        send = AsyncMock()
        with patch.object(self.app.bot, 'send_message', send):
            asyncio.run(self.app.send_rental_admin_logs())
            asyncio.run(self.app.send_rental_admin_logs())
        self.assertEqual(send.await_count, 1)
        self.assertTrue(send.call_args.kwargs['disable_notification'])
        self.assertIn('&lt;Gift&gt;', send.call_args.args[1])

    def test_admin_log_failure_backs_off_without_losing_event(self):
        oid = self.order(status='sending')
        self.orders.activate(oid, int(time.time()) + 86400)
        send = AsyncMock(side_effect=RuntimeError('offline'))
        with patch.object(self.app.bot, 'send_message', send):
            asyncio.run(self.app.send_rental_admin_logs())
            asyncio.run(self.app.send_rental_admin_logs())
        self.assertEqual(send.await_count, 1)
        row = self.db.fetchone('SELECT * FROM rental_admin_logs')
        self.assertIsNone(row['sent_at'])
        self.assertGreater(row['next_attempt'], int(time.time()))
        self.db.execute('UPDATE rental_admin_logs SET next_attempt=0')
        with patch.object(self.app.bot, 'send_message', AsyncMock()):
            asyncio.run(self.app.send_rental_admin_logs())
        self.assertIsNotNone(self.db.scalar('SELECT sent_at FROM rental_admin_logs'))

    def test_rental_stats_count_buyers_not_quotes_and_separate_currencies(self):
        self.order(name='unpaid')
        star = self.order(name='star', status='sending')
        ton = self.order(name='ton', status='sending')
        self.db.execute("UPDATE rental_orders SET paid_stars=25,refund_status='refunded' WHERE order_id=?", (star,))
        self.db.execute("UPDATE rental_orders SET payment_method='ton',ton_received_nano=1200000000 WHERE order_id=?", (ton,))
        for oid in (star, ton):
            self.orders.activate(oid, int(time.time()) + 86400)
        report = self.db.rental_stats(None, None)
        self.assertEqual((report['successful'], report['buyers'], report['repeat_buyers']), (2, 1, 1))
        self.assertEqual((report['stars_received'], report['stars_refunded'], report['ton_received']), (25, 25, 1200000000))
        self.assertEqual(self.db.rental_stats('2100-01-01', None)['successful'], 0)


    def test_stats_renders_one_message_or_csv(self):
        message = SimpleNamespace(text='/stats all', answer=AsyncMock(), answer_document=AsyncMock())
        with patch.object(self.app, 'deny_admin', AsyncMock(return_value=False)):
            asyncio.run(self.app.command_stats(message))
            self.assertEqual(message.answer.await_count, 1)
            self.assertLess(len(message.answer.call_args.args[0]), 4096)
            self.assertIn('Поступления', message.answer.call_args.args[0])
            message.text = '/stats all csv'
            asyncio.run(self.app.command_stats(message))
            self.assertEqual(message.answer.await_count, 1)
            self.assertEqual(message.answer_document.await_count, 1)


if __name__ == '__main__':
    unittest.main()
