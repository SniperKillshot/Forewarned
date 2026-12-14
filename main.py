"""
Forewarned - Home Assistant Weather Alerting & EOC State Monitor
"""
import os
import logging
import asyncio
from flask import Flask
from threading import Thread

from src.config import load_config
from src.weather_monitor import WeatherMonitor
from src.eoc_monitor import EOCMonitor
from src.web_ui import create_app, app_state, update_local_alert_state
from src.ha_integration import HomeAssistantClient
from src.local_alert_manager import LocalAlertManager
from src.voip_integration import VOIPIntegration
from src.mqtt_integration import MQTTIntegration
from src.tak_feed import TakChannels

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


async def run_monitors():
    """Run the monitoring tasks"""
    config = load_config()
    
    # Initialize Home Assistant client
    ha_client = HomeAssistantClient(
        supervisor_token=os.getenv('SUPERVISOR_TOKEN')
    )
    
    # Initialize VOIP integration (if configured)
    voip_integration = None
    if 'voip' in config and config['voip'].get('enabled', False):
        logger.info("Initializing VOIP integration...")
        voip_integration = VOIPIntegration(
            config.get('voip', {}),
            lambda: app_state.get('local_alert_state', {})
        )
        logger.info(f"VOIP integration initialized with backend: {config['voip'].get('backend', 'webhook')}")
    
    # Initialize MQTT integration (if configured)
    mqtt_client = None
    if 'mqtt' in config and config['mqtt'].get('enabled', False):
        logger.info("MQTT integration enabled - attempting to connect...")
        mqtt_client = MQTTIntegration(
            config.get('mqtt', {}),
            state_change_callback=None  # Will be set by alert_manager
        )
        
        # Connect to MQTT broker
        if await mqtt_client.connect():
            logger.info("✓ MQTT integration connected successfully")
        else:
            logger.warning("✗ MQTT connection failed - manual switches will use REST API fallback")
            logger.warning("To enable MQTT: Install Mosquitto addon and set mqtt_enabled=true in addon config")
            mqtt_client = None
    else:
        logger.info("MQTT integration disabled - manual switches will use REST API (no unique IDs)")
    
    # Initialize local alert manager
    alert_manager = LocalAlertManager(
        config, 
        ha_client, 
        update_local_alert_state,
        voip_integration=voip_integration,
        mqtt_client=mqtt_client
    )
    
    # Initialize manual override switches in HA
    await alert_manager.initialize_manual_switches()
    logger.info("Manual override switches initialized")
    
    # Store alert manager in app state for access by monitors
    app_state['alert_manager'] = alert_manager
    app_state['voip_integration'] = voip_integration
    
    # Initialize TAK Server feed (if configured)
    tak_feed = None
    tak_config = config.get('tak', {})
    if tak_config.get('enabled') and tak_config.get('host'):
        data_dir = '/data' if os.path.isdir('/data') else os.path.dirname(os.path.abspath(__file__))
        tak_feed = TakChannels(tak_config, data_dir)
        channels = [f.channel for f in tak_feed.feeds]
        if channels:
            logger.info(f"TAK feed enabled: {', '.join(channels)} warnings to {tak_config['host']}:{tak_config['port']}")
        else:
            logger.warning(f"TAK feed enabled but no state has a certificate in {tak_config['cert_dir']} - feed disabled")
            tak_feed = None
    elif tak_config.get('enabled'):
        logger.warning("TAK feed enabled but tak_host is empty - feed disabled")

    # Initialize monitors with shared state
    weather_monitor = WeatherMonitor(config, ha_client, app_state, tak_feed=tak_feed)
    eoc_monitor = EOCMonitor(config, ha_client, app_state)
    
    # Start monitoring tasks
    await asyncio.gather(
        weather_monitor.start(),
        eoc_monitor.start()
    )


def start_monitoring():
    """Start the monitoring loop in async context"""
    asyncio.run(run_monitors())


def main():
    """Main entry point"""
    logger.info("=" * 60)
    logger.info("Starting Forewarned - Weather & EOC Monitor")
    logger.info("=" * 60)
    
    try:
        # Load configuration
        config = load_config()
        
        # Start monitoring in background thread
        monitor_thread = Thread(target=start_monitoring, daemon=True)
        monitor_thread.start()
        
        # Start web UI
        app = create_app()

        port = int(os.getenv('PORT', 5000))
        logger.info(f"Starting web server on port {port}")
        app.run(host='0.0.0.0', port=port, debug=False)
        
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        raise


if __name__ == '__main__':
    main()
