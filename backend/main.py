from application import create_application

app = create_application(register_routes=True, run_server=__name__ == "__main__")
