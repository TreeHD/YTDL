#!/usr/bin/env python3
"""
YTDL Telegram Bot - Main Entry Point
A Telegram bot for downloading videos from YouTube and other platforms.
"""

import asyncio
import os
import reliability
import logging
from functools import partial

from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, 
    CallbackQueryHandler, filters
)

from config import load_config, DOWNLOAD_DIR, check_ffmpeg
from database import init_db
from handlers import (
    start, handle_music_command, handle_mp3_command, handle_quality_command,
    handle_playlist_command, handle_message, 
    handle_subscribe_video, handle_subscribe_live,
    handle_unsubscribe, handle_subscriptions, cancel_callback, audio_callback,
    handle_settings, settings_callback, stop_live_callback, fromstart_callback,
    retry_upload_callback,
    handle_upgrade, handle_cookie_document
)
from queue_processor import (
    process_queue, process_playlist_queue, has_active_downloads,
    start_upload_retry_worker, stop_upload_retry_tasks, retry_upload_job, restore_upload_jobs,
    collect_downloads, download_storage_worker,
)
from subscription import SubscriptionMonitor
from upgrader import daily_upgrade_loop

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

# Global queues
request_queue = reliability.TrackedQueue('download')
playlist_queue = reliability.TrackedQueue('playlist')

def main():
    """Main entry point."""
    # Load config
    config = load_config()
    
    if not config.get('bot_token') or config.get('bot_token') == 'YOUR_BOT_TOKEN_HERE':
        print("ERROR: BOT_TOKEN is missing. Set it via environment variable.")
        exit(1)
    
    # Initialize database
    init_db()
    
    # Retain interrupted recordings and pending uploads.
    reliability.initialize()
    try:
        os.unlink(reliability.HEARTBEAT)
    except FileNotFoundError:
        pass
    
    api_url = config.get('api_url', 'https://api.telegram.org/bot')
    
    # Build application
    builder = ApplicationBuilder().token(config['bot_token'])
    builder.connection_pool_size(1024)
    builder.read_timeout(300)
    builder.write_timeout(300)
    builder.connect_timeout(300)
    builder.pool_timeout(300)

    if api_url:
        builder.base_url(api_url)
        # Files must be fetched from the same Bot API server as getFile.
        builder.base_file_url(api_url.rstrip('/').removesuffix('/bot') + '/file/bot')
        print(f"Using API Server: {api_url}")
        
    application = builder.build()

    async def report_error(update, context):
        logger.error('Unhandled Telegram handler error', exc_info=context.error)
        chat = getattr(update, 'effective_chat', None)
        if chat:
            reliability.STORE.notice(chat.id, '🔥 YTDL request failed: ' + reliability.clean(context.error))

    application.add_error_handler(report_error)
    
    # --- Register Handlers ---
    
    # Basic commands
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('help', start))
    application.add_handler(CommandHandler('upgrade', handle_upgrade))
    
    # Quality commands
    for quality in ['download', '1080', '720', '480', '360', '240']:
        application.add_handler(CommandHandler(
            quality, 
            lambda update, context: handle_quality_command(update, context, request_queue)
        ))
    
    # Music command
    application.add_handler(CommandHandler(
        'music', 
        lambda update, context: handle_music_command(update, context, request_queue)
    ))
    
    # MP3 command
    application.add_handler(CommandHandler(
        'mp3',
        lambda update, context: handle_mp3_command(update, context, request_queue)
    ))
    
    # Playlist command
    application.add_handler(CommandHandler(
        'playlist', 
        lambda update, context: handle_playlist_command(update, context, playlist_queue)
    ))
    
    # Subscription commands
    application.add_handler(CommandHandler('subvideo', handle_subscribe_video))
    application.add_handler(CommandHandler('sublive', handle_subscribe_live))
    application.add_handler(CommandHandler('subscribe', handle_subscribe_video)) # Default legacy
    
    application.add_handler(CommandHandler('unsubvideo', handle_unsubscribe))
    application.add_handler(CommandHandler('unsublive', handle_unsubscribe))
    application.add_handler(CommandHandler('unsubscribe', handle_unsubscribe))
    
    application.add_handler(CommandHandler('subscriptions', handle_subscriptions))
    application.add_handler(CommandHandler('subs', handle_subscriptions))  # Alias
    application.add_handler(CommandHandler('settings', handle_settings))
    
    application.add_handler(MessageHandler(filters.Document.ALL, handle_cookie_document))

    # Message handler for direct URLs
    application.add_handler(MessageHandler(
        filters.TEXT & (~filters.COMMAND), 
        lambda update, context: handle_message(update, context, request_queue)
    ))
    
    # Callback handlers
    application.add_handler(CallbackQueryHandler(cancel_callback, pattern="^cancel:"))
    application.add_handler(CallbackQueryHandler(retry_upload_callback, pattern="^retryupload:"))
    application.add_handler(CallbackQueryHandler(stop_live_callback, pattern="^stoplive:"))
    application.add_handler(CallbackQueryHandler(fromstart_callback, pattern="^fromstart:"))
    application.add_handler(CallbackQueryHandler(audio_callback, pattern="^audio:"))
    application.add_handler(CallbackQueryHandler(settings_callback, pattern="^(set_mode|set_res:)"))
    
    # Task holders for graceful shutdown
    task_holders = {
        'queue_task': None,
        'playlist_task': None,
        'upload_retry_task': None,
        'daily_upgrade_task': None,
        'subscription_monitor': None
    }

    async def post_init(app):
        """Called after the Application is fully initialized."""
        # Store queues in bot_data for accessibility in handlers
        app.bot_data['request_queue'] = request_queue
        app.bot_data['playlist_queue'] = playlist_queue
        app.bot_data['retry_upload_job'] = retry_upload_job
        app.bot_data['has_active_downloads'] = lambda: has_active_downloads(
            request_queue, playlist_queue
        )

        restore_upload_jobs(app)
        recovered = reliability.STORE.recover()
        logger.info('Recovered %s interrupted tasks', recovered)
        collect_downloads()
        task_holders['storage_task'] = asyncio.create_task(download_storage_worker())
        task_holders['notification_task'] = asyncio.create_task(reliability.notification_worker(app.bot))

        # Start queue processors
        task_holders['queue_task'] = asyncio.create_task(process_queue(app, request_queue))
        task_holders['playlist_task'] = asyncio.create_task(process_playlist_queue(app, playlist_queue))
        task_holders['upload_retry_task'] = start_upload_retry_worker()

        if config.get('ytdlp_daily_update', True):
            task_holders['daily_upgrade_task'] = asyncio.create_task(
                daily_upgrade_loop(
                    lambda: has_active_downloads(request_queue, playlist_queue)
                )
            )
        else:
            logger.info("Daily yt-dlp update is disabled.")
        
        # Start subscription monitor
        monitor = SubscriptionMonitor(app, request_queue)
        await monitor.start()
        task_holders['subscription_monitor'] = monitor
        task_holders['heartbeat_task'] = asyncio.create_task(reliability.heartbeat_worker(task_holders, monitor))
        
        logger.info("All background tasks started.")

    async def post_shutdown(app):
        """Called before the Application shuts down."""
        # Stop subscription monitor
        monitor = task_holders.get('subscription_monitor')
        if monitor:
            await monitor.stop()

        await stop_upload_retry_tasks()
        
        # Cancel queue tasks
        for task_name in ['heartbeat_task', 'storage_task', 'notification_task', 'queue_task', 'playlist_task', 'upload_retry_task', 'daily_upgrade_task']:
            task = task_holders.get(task_name)
            if task and not task.done():
                logger.info(f"Canceling {task_name}...")
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        
        logger.info("All background tasks stopped.")

    application.post_init = post_init
    application.post_shutdown = post_shutdown
    
    # Print startup info
    print("=" * 50)
    print("🎬 YTDL Telegram Bot")
    print("=" * 50)
    print(f"📁 Download directory: {DOWNLOAD_DIR}")
    print(f"🌐 API URL: {api_url}")
    
    if not check_ffmpeg():
        print("⚠️  WARNING: FFmpeg not detected! >2GB splitting will not work.")
    else:
        print("✅ FFmpeg detected")
    
    print("=" * 50)
    print("Bot is running...")
    print("=" * 50)
    
    application.run_polling()

if __name__ == '__main__':
    main()
