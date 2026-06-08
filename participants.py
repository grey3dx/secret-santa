import csv

class SecretSantaParticipant:
    def __init__(self, timestamp, username, name, phone_number, email, address1, address2, city, state, country, zipcode, comments, *args, **kwargs):
        self.name = name
        self.username = username
        self.email = email
        self.address = ", ".join([x for x in [address1, address2, city, state, country, zipcode] if x])
        self.phone_number = phone_number
        self.comments = comments

    def get_username(self):
        return self.username

    def __str__(self):
        return f"{self.name} ({self.email})"

    def __repr__(self):
        return f"{self.name} ({self.email})"

def read_participants(file_path):
    participants = []
    try:
        with open(file_path, 'r') as file:
            reader = csv.reader(file)
            headers = next(reader)  # Assuming the first row contains headers

            for row in reader:
                if len(row) == len(headers):  # Ensure the number of columns match headers
                    print(row)
                    participant_data = dict(zip(headers, row))
                    print(participant_data)
                    participant = SecretSantaParticipant(**participant_data)
                    participants.append(participant)
                else:
                    print(f"Skipping row {row} as it doesn't match the expected format.")

        return participants

    except FileNotFoundError:
        print(f"Error: File not found at {file_path}")
        return []
    except Exception as e:
        print(f"An error occurred: {e}")
        return []


if __name__ == "__main__":
    csv_file_path = 'responses.csv'
    secret_santa_participants = read_participants(csv_file_path)

    for participant in secret_santa_participants:
        print(participant)
