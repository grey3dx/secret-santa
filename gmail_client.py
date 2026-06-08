import smtplib, ssl
from email.message import EmailMessage
from email_client import html
from datetime import datetime

# Email account credentials and content
email_sender = 'sandeeprajendran93@gmail.com'
email_password = 'lololol jkjkjk fill the actual shit' # Use the generated App Password, not your actual Gmail password

def sendEmail(santa, person):
    current_year = datetime.now().year
    subject = 'Secret Santa ' + str(current_year)
    print(subject)
    mail_body = html(santa, person)

    santa_temp = santa.get_username()
    file = open("results/" + santa_temp + ".html", "w")
    file.write(mail_body)
    file.close()

    send_email(santa, subject, mail_body)
    return


def send_email(santa, subject, content_html):

    # Create the email message object
    msg = EmailMessage()
    msg.set_content(content_html, subtype="html")
    msg['Subject'] = subject
    msg['From'] = email_sender
    msg['To'] = santa.email
    
    # Gmail SMTP server configuration
    smtp_server = "smtp.gmail.com"
    smtp_port = 587 # Port 587 for STARTTLS
    
    try:
        # Create a secure SSL context
        context = ssl.create_default_context()
    
        # Connect to the server and log in
        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.ehlo() # Can be omitted
            server.starttls(context=context) # Secure the connection
            server.ehlo() # Can be omitted
            server.login(email_sender, email_password)
                    
            # Send the email
            server.send_message(msg)
            print("Email sent successfully!")
    
    except smtplib.SMTPAuthenticationError:
        print("Authentication error. Please check your email and App Password.")
    except Exception as e:
        print(f"An error occurred: {e}")


def fire_emails_gmail(ss_list):
	for santa, santee in ss_list:
		sendEmail(santa, santee)
