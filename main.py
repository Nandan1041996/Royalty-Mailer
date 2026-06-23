import os
import pandas as pd
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from dotenv import load_dotenv
from datetime import datetime
import logging
from sqlalchemy import create_engine

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler('mailer_cron.log'),
        logging.StreamHandler()
    ]
)

# Load environment variables
load_dotenv()

# Database Config
DB_HOST = os.getenv('DB_HOST')
DB_PORT = os.getenv('DB_PORT')
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_OCR_NAME = os.getenv('DB_OCR_NAME')
DB_ROYALTY_NAME = os.getenv('DB_ROYALTY_NAME')
DB_MAIL_DB_NAME = os.getenv('DB_MAIL_DB_NAME')

# SMTP Config
SMTP_HOST = os.getenv('SMTP_HOST')
SMTP_PORT = int(os.getenv('SMTP_PORT', 587))
SMTP_USER = os.getenv('SMTP_USER')
SMTP_PASSWORD = os.getenv('SMTP_PASSWORD')
EMAIL_SENDER = os.getenv('EMAIL_SENDER')

def get_db_engine(db_name):
    # Using SQLAlchemy engine for pandas compatibility
    return create_engine(f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{db_name}")

def fetch_pending_royalty_passes():
    """
    Connect to CGW_OCR DB and fetch royalty passes where 
    current time > journey_end_date + 2 hours.
    """
    engine = get_db_engine(DB_OCR_NAME)
    query = """
        SELECT *,
               EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - TO_TIMESTAMP(journey_end_date, 'DD/MM/YYYY HH12:MI AM')))/3600 AS delay_hours
        FROM public.royalty_pass
        WHERE journey_end_date IS NOT NULL 
          AND journey_end_date != ''
          AND CURRENT_TIMESTAMP >= (TO_TIMESTAMP(journey_end_date, 'DD/MM/YYYY HH12:MI AM') + INTERVAL '2 hours')
    """
    df_passes = pd.read_sql(query, engine)
    return df_passes

def fetch_logged_rcodes():
    """
    Connect to Royalty_pass DB and fetch all rcodes from royalty_pass_logs
    """
    engine = get_db_engine(DB_ROYALTY_NAME)
    query = "SELECT rcode FROM public.royalty_pass_logs"
    df_logs = pd.read_sql(query, engine)
    # Return as a set for faster lookup
    return set(df_logs['rcode'].dropna().unique())

def fetch_email_mapping():
    """
    Fetch the mapping of leaseholder_Code to email address from the new Mailer database.
    """
    try:
        engine = get_db_engine(DB_MAIL_DB_NAME)
        # Assuming the table is named email_mapping
        query = "SELECT leaseholder_code, email_address, email_address_12hr FROM public.email_mapping"
        df_mapping = pd.read_sql(query, engine)
        
        mapping = {}
        for _, row in df_mapping.iterrows():
            mapping[row['leaseholder_code']] = {
                '2hr': row['email_address'],
                '12hr': row['email_address_12hr'] if 'email_address_12hr' in row and pd.notna(row['email_address_12hr']) else None
            }
        return mapping
    except Exception as e:
        logging.info(f"Warning: Could not fetch email mapping from {DB_MAIL_DB_NAME} due to: {e}")
        logging.info("Please ensure the 'email_mapping' table exists with columns 'leaseholder_code', 'email_address', and 'email_address_12hr'.")
        return {}

def log_sent_email(to_email, leaseholder_code, passes_count, royalty_codes, alert_type):
    """
    Log the sent email to the new Mailer database.
    """
    try:
        engine = get_db_engine(DB_MAIL_DB_NAME)
        # Using a direct SQL execution for simple insert or pandas to_sql
        df_log = pd.DataFrame([{
            'to_email': to_email,
            'leaseholder_code': leaseholder_code,
            'passes_count': passes_count,
            'royalty_codes': royalty_codes,
            'alert_type': alert_type,
            'sent_at': datetime.now()
        }])
        df_log.to_sql('email_logs', engine, if_exists='append', index=False)
        logging.info(f"Logged email sent to {to_email} for leaseholder {leaseholder_code} (Type: {alert_type})")
    except Exception as e:
        logging.info(f"Warning: Failed to log email to database: {e}")


def send_email(to_email, leaseholder_code, df_pending, alert_type="2HR"):
    """
    Send an email with a tabular view of the pending records and log it.
    """
    if not to_email or pd.isna(to_email):
        logging.info(f"Skipping {alert_type} email for leaseholder {leaseholder_code}: No valid recipient address found.")
        return

    # Extract comma separated royalty codes before modifying dataframe
    royalty_codes = ", ".join(df_pending['royalty_pass_no'].astype(str).tolist())

    msg = MIMEMultipart()
    msg['From'] = EMAIL_SENDER
    msg['To'] = to_email
    
    if alert_type == "12HR":
        msg['Subject'] = "URGENT ACTION: 12HR Time Exceeded for Pending Royalty Passes"
        headline = "URGENT ACTION: 12HR Time Exceeded for Pending Royalty Passes"
        paragraph = "The following royalty passes have exceeded their journey end date by 12 hours and require URGENT attention."
    else:
        msg['Subject'] = "ACTION REQUIRED: 2 HR   Time Exceeded for Pending Royalty Passes"
        headline = "ACTION REQUIRED: 2 HR   Time Exceeded for Pending Royalty Passes"
        paragraph = "The following royalty passes have exceeded their journey end date by 2 hours and require your immediate attention."

    # Drop the requested columns (note: buyer_mobile_number is kept)
    cols_to_drop = [
        'id', 'copy_for', 'carrier_type', 'mineral_grade', 'registered_concession_holder',
        'source_of_place', 'name_of_purchaser', 'check_post_name', 'driver_licence_no',
        'royalty_dmf_tcs_total', 'pan_gstin', 'weigh_bridge', 'source_file', 'doc_type', 
        'created_at', 'royalty', 'dmf', 'tcs', 'nmet', 'total', 'pan_no', 'gstin'
    ]
    df_email = df_pending.drop(columns=cols_to_drop, errors='ignore')

    # Reorder columns as requested
    preferred_order = [
        'leaseholder_code', 'royalty_pass_no', 'journey_start_date', 'journey_end_date', 
        'route', 'time_allowed', 'driver_name', 'buyer_mobile_number'
    ]
    remaining_cols = [c for c in df_email.columns if c not in preferred_order]
    final_order = [c for c in preferred_order if c in df_email.columns] + remaining_cols
    df_email = df_email[final_order]

    # Apply specific column names
    rename_map = {
        'route': 'Expected Journey Route',
        'time_allowed': 'Journey Duration',
        'buyer_mobile_number': 'Driver Mobile'
    }
    df_email = df_email.rename(columns=rename_map)

    # Title case any remaining columns that weren't specifically renamed
    df_email.columns = [col.replace('_', ' ').title() if col not in rename_map.values() else col for col in df_email.columns]


    # Convert dataframe to HTML table
    html_table = df_email.to_html(index=False, border=0, classes='styled-table')
    
    html_content = f"""
    <html>
    <head>
    <style>
        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            color: #333;
            background-color: #f9f9f9;
            padding: 20px;
        }}
        .container {{
            background-color: #ffffff;
            padding: 30px;
            border-radius: 8px;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
            max-width: 100%;
        }}
        .table-wrapper {{
            max-height: 400px;
            overflow-y: auto;
            overflow-x: auto;
            border-radius: 5px;
            box-shadow: 0 0 20px rgba(0, 0, 0, 0.05);
            margin: 25px 0;
        }}
        h2 {{
            color: #1E3A8A;
            border-bottom: 2px solid #E5E7EB;
            padding-bottom: 12px;
            font-weight: 600;
        }}
        p {{
            font-size: 14px;
            line-height: 1.6;
        }}
        .styled-table {{
            border-collapse: collapse;
            font-size: 0.9em;
            font-family: sans-serif;
            min-width: 400px;
            width: 100%;
            overflow: hidden;
        }}
        .styled-table thead tr {{
            text-align: left;
            font-weight: 600;
        }}
        .styled-table th {{
            padding: 12px 15px;
            border: 1px solid #e0e0e0;
            background-color: #1E3A8A;
            color: #ffffff;
            position: sticky;
            top: 0;
            z-index: 1;
        }}
        .styled-table td {{
            padding: 12px 15px;
            border: 1px solid #e0e0e0;
        }}
        .styled-table tbody tr {{
            border-bottom: 1px solid #dddddd;
        }}
        .styled-table tbody tr:nth-of-type(even) {{
            background-color: #f3f3f3;
        }}
        .styled-table tbody tr:last-of-type {{
            border-bottom: 2px solid #1E3A8A;
        }}
        .footer {{
            margin-top: 30px;
            font-size: 12px;
            color: #777;
            text-align: center;
        }}
    </style>
    </head>
    <body>
        <div class="container">
            <h2>{headline}</h2>
            <p>Hello,</p>
            <p>{paragraph}</p>
            <p>Please review the details below:</p>
            <div class="table-wrapper">
                {html_table}
            </div>
            <p>Thank you,</p>
            <p><strong>Ghcl Mailing Assistance</strong></p>
        </div>
        <div class="footer">
            <p>This is an automated message. Please do not reply directly to this email.</p>
        </div>
    </body>
    </html>
    """
    
    msg.attach(MIMEText(html_content, 'html'))
    
    try:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
        server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)
        server.quit()
        logging.info(f"Successfully sent email to {to_email}")
        
        # Log the success
        log_sent_email(to_email, leaseholder_code, len(df_pending), royalty_codes, alert_type)
    except Exception as e:
        logging.info(f"Failed to send email to {to_email}. Error: {e}")

def main():
    logging.info(f"Starting Royalty Mailer Job at {datetime.now()}")
    
    logging.info("Fetching pending passes from CGW_OCR database...")
    df_passes = fetch_pending_royalty_passes()
    if df_passes.empty:
        logging.info("No pending passes found. Exiting.")
        return
        
    logging.info("Fetching logged rcodes from Royalty_pass database...")
    logged_rcodes = fetch_logged_rcodes()
    
    # Filter out passes that are already in the logs
    logging.info("Filtering passes...")
    df_filtered = df_passes[~df_passes['royalty_pass_no'].isin(logged_rcodes)]
    
    if df_filtered.empty:
        logging.info("All passes are already logged. Nothing to send. Exiting.")
        return
        
    logging.info(f"Found {len(df_filtered)} pending passes. Fetching email mapping...")
    email_mapping = fetch_email_mapping()
    
    # Group by leaseholder_code and send emails
    grouped = df_filtered.groupby('leaseholder_code')
    for leaseholder_code, group_df in grouped:
        logging.info(f"Processing {len(group_df)} records for leaseholder: {leaseholder_code}")
        
        mapping = email_mapping.get(leaseholder_code, {})
        to_email_2hr = mapping.get('2hr')
        to_email_12hr = mapping.get('12hr')
        
        df_12hr = group_df[group_df['delay_hours'] >= 12]
        df_2hr = group_df[group_df['delay_hours'] < 12]
        
        if not df_2hr.empty:
            if to_email_2hr:
                send_email(to_email_2hr, leaseholder_code, df_2hr, alert_type="2HR")
            else:
                logging.info(f"Could not find 2hr email mapping for leaseholder_code: {leaseholder_code}")
                
        if not df_12hr.empty:
            if to_email_12hr:
                send_email(to_email_12hr, leaseholder_code, df_12hr, alert_type="12HR")
            else:
                logging.info(f"Could not find 12hr email mapping for leaseholder_code: {leaseholder_code}")
            
    logging.info("Job completed successfully.")

if __name__ == "__main__":
    main()
