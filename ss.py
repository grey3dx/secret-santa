from participants import read_participants
from preprocess import initialize_dicts, create_object_list
from generator import secret_santa
from email_client import fire_emails
from gmail_client import fire_emails_gmail

# from email_client import *

responses = "responses_2025.csv"

def main():
    participants = read_participants(responses)

    print(participants)
    if participants == []:
        print("No Participants bro")
        return

    ss_map = {}
    while (not ss_map):
        try:
            potentials = initialize_dicts(participants)
            print(potentials)
            ss_map = secret_santa(potentials)
        except:
            pass

    ss_tuples = create_object_list(participants, ss_map)
    print(ss_tuples)

    fire_emails_gmail(ss_tuples)


if __name__ == "__main__":
    main()
