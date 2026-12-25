using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;


static class LoginPolicy {
 public const int Flags=84, Failures=85, Deadline=86, Payload=94;
 public const byte AutoErase=1, Uninitialized=2;
 public static bool RecordFailure(byte[] record,DateTime now) {
  int count=Math.Min(10,record[Failures]+1);
  record[Failures]=(byte)count;
  if(count>=5)BitConverter.GetBytes(now.AddMinutes(1 << (count-5)).Ticks).CopyTo(record,Deadline);
  return count==10 && (record[Flags]&AutoErase)!=0;
 }
 public static void RemoveProfile(string disk,string state,byte[] record) {
  using(var file=File.Open(disk,FileMode.Open,FileAccess.Read,FileShare.Delete)) {
   CheckDisk(file,record);
   File.Delete(disk);
  }
  File.Delete(state);
 }
 public static bool Matches(byte[] source,int offset,byte[] expected) {
  int difference=0;
  for(int i=0;i<expected.Length;i++)difference |= source[offset+i]^expected[i];
  return difference==0;
 }
 public static byte[] Header(FileStream disk) {
  byte[] header=new byte[4096];
  if(disk.Read(header,0,header.Length)!=header.Length || !Matches(header,0,new byte[]{76,85,75,83,186,190}))
   throw new InvalidDataException("Неверный формат диска профиля.");
  using(var hash=SHA256.Create())return hash.ComputeHash(header);
 }
 public static void CheckDisk(FileStream file,byte[] record) {
  if(!Matches(record,52,Header(file)))throw new InvalidDataException("Диск не соответствует профилю.");
 }
}

// One exclusive session per portable installation, including the login dialog.
sealed class Profile : IDisposable {
 readonly string root = AppDomain.CurrentDomain.BaseDirectory;
 readonly FileStream session;
 readonly string pipeName = "PocketOS-" + Guid.NewGuid().ToString("N");
 readonly DispatcherTimer timer = new DispatcherTimer();
 readonly PasswordBox password = new PasswordBox();
 readonly PasswordBox confirmation = new PasswordBox();
 readonly CheckBox erase = new CheckBox();
 readonly TextBlock message = new TextBlock { TextWrapping=TextWrapping.Wrap, MinHeight=48 };
 readonly Button submit = new Button { IsDefault=true, Padding=new Thickness(16,7,16,7) };
 readonly Window dialog;
 readonly SetupPage page;
 readonly StackPanel form;
 NamedPipeServerStream pipe;
 byte[] secret;
 byte[] record;
 bool setup;
 string State { get { return Path.Combine(root,"profile.dat"); } }
 string Disk { get { return Path.Combine(root,"profile.luks"); } }
 string PipePath { get { return @"\\.\pipe\" + pipeName; } }

 // v1: magic, salt, verifier, LUKS header digest, flags, failures, UTC ticks, checksum.

 [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
 static extern bool MoveFileEx(string from,string to,uint flags);
 [DllImport("bcrypt.dll", CharSet=CharSet.Unicode,ExactSpelling=true)]
 static extern int BCryptOpenAlgorithmProvider(out IntPtr handle,string algorithm,string provider,uint flags);
 [DllImport("bcrypt.dll")]
 static extern int BCryptDeriveKeyPBKDF2(IntPtr handle,byte[] password,int length,byte[] salt,int saltLength,ulong iterations,byte[] output,int size,uint flags);
 [DllImport("bcrypt.dll")]
 static extern int BCryptCloseAlgorithmProvider(IntPtr handle,uint flags);

 static byte[] Derive(string text,byte[] state) {
  byte[] input=Encoding.UTF8.GetBytes(text), salt=new byte[16], output=new byte[32];
  Buffer.BlockCopy(state,4,salt,0,16);
  IntPtr handle=IntPtr.Zero;
  try {
   if(BCryptOpenAlgorithmProvider(out handle,"SHA256",null,8)!=0 ||
      BCryptDeriveKeyPBKDF2(handle,input,input.Length,salt,salt.Length,600000,output,output.Length,0)!=0)
    throw new CryptographicException("Ошибка получения ключа профиля.");
   return output;
  } finally {
   Array.Clear(input,0,input.Length);
   if(handle!=IntPtr.Zero)BCryptCloseAlgorithmProvider(handle,0);
  }
 }
 void Save() {
  using(var hash=SHA256.Create())hash.ComputeHash(record,0,LoginPolicy.Payload).CopyTo(record,LoginPolicy.Payload);
  string temp=State+"."+Guid.NewGuid().ToString("N");
  using(var file=new FileStream(temp,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
   file.Write(record,0,record.Length);
   file.Flush(true);
  }
  // Same-volume replacement with write-through, including on exFAT.
  if(!MoveFileEx(temp,State,0x1 | 0x8))throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
 }
 public Profile(Window owner) {
  session=new FileStream(Path.Combine(root,"profile.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None);
  try {
   setup=!File.Exists(State) && !File.Exists(Disk);
   if(!setup) {
    if(new FileInfo(State).Length!=LoginPolicy.Payload+32)throw new InvalidDataException("Повреждены настройки профиля.");
    record=File.ReadAllBytes(State);
    using(var hash=SHA256.Create()) {
     if(!LoginPolicy.Matches(record,0,Encoding.ASCII.GetBytes("POS1")) || !LoginPolicy.Matches(record,LoginPolicy.Payload,hash.ComputeHash(record,0,LoginPolicy.Payload)) ||
        record[LoginPolicy.Flags]>3 || record[LoginPolicy.Failures]>10)
      throw new InvalidDataException("Повреждены настройки профиля.");
    }
    using(var file=File.OpenRead(Disk))LoginPolicy.CheckDisk(file,record);
   }
   dialog=owner;
   page=new SetupPage(owner);
   var panel=form=new StackPanel { Width=480,Margin=new Thickness(26) };

   panel.Children.Add(new TextBlock { Text=setup?"Первая настройка · Защита данных":"Вход в PocketOS",FontSize=22 });
   panel.Children.Add(new TextBlock { Text=setup?"Пароль профиля (от 12 символов)":"Пароль профиля",Margin=new Thickness(0,20,0,6) });
   password.FontSize=18;
   panel.Children.Add(SetupPage.Field(password));
   if(setup) {
    panel.Children.Add(new TextBlock { Text="Повторите пароль",Margin=new Thickness(0,12,0,6) });
    confirmation.FontSize=18;
    panel.Children.Add(SetupPage.Field(confirmation));
    erase.Content="Автостирание после 10 ошибок входа подряд";
    erase.Margin=new Thickness(0,16,0,10);
    panel.Children.Add(erase);
    message.Text="Личный диск займёт около 3 ГиБ. Сохраните пароль в надёжном месте. Восстановление пароля недоступно.";
   }
   panel.Children.Add(message);
   submit.Content=setup?"Создать профиль":"Войти";
   submit.Click+=(s,e)=>Submit();
   panel.Children.Add(submit);
   timer.Interval=TimeSpan.FromSeconds(1);
   timer.Tick+=(s,e)=>UpdateDelay();
   dialog.Closed+=(s,e)=>timer.Stop();
  } catch {session.Dispose();throw;}
 }
 public bool Login() {
  if(!setup)UpdateDelay();
  try {return page.Run(form,password);} finally {timer.Stop();}
 }
 void UpdateDelay() {
  if(record[LoginPolicy.Failures]==10 && (record[LoginPolicy.Flags]&LoginPolicy.AutoErase)!=0) {
   submit.IsEnabled=password.IsEnabled=false;
   message.Text="Вход заблокирован. Автостирание не завершилось.";
   return;
  }
  long ticks=BitConverter.ToInt64(record,LoginPolicy.Deadline)-DateTime.UtcNow.Ticks;
  bool waiting=ticks>0;
  submit.IsEnabled=password.IsEnabled=!waiting;
  if(waiting) {
   message.Text="Повторите через "+TimeSpan.FromTicks(ticks).ToString(@"hh\:mm\:ss");
   timer.Start();
  } else if(timer.IsEnabled) {
   timer.Stop();
   message.Text="";
   password.Focus();
  }
 }
 void Submit() {
  if(!submit.IsEnabled)return;
  string text=password.Password;
  if(text.Length==0)return;
  if(setup && (text.Length<12 || text!=confirmation.Password)) {
   message.Text="Введите одинаковые пароли длиной от 12 символов.";
   return;
  }
  if(setup && erase.IsChecked==true && MessageBox.Show(dialog,
    "Десятая ошибка подряд при входе удалит личный диск PocketOS со всеми документами и настройками KDE. Любой человек с флешкой сможет вызвать удаление. Включить?",
    "Автостирание",MessageBoxButton.YesNo,MessageBoxImage.Warning,MessageBoxResult.No)!=MessageBoxResult.Yes)return;
  password.Clear();
  confirmation.Clear();
  submit.IsEnabled=false;
  try {
   if(setup) {
    record=new byte[LoginPolicy.Payload+32];
    Encoding.ASCII.GetBytes("POS1").CopyTo(record,0);
    byte[] salt=new byte[16];
    using(var random=RandomNumberGenerator.Create())random.GetBytes(salt);
    salt.CopyTo(record,4);
    record[LoginPolicy.Flags]=(byte)(LoginPolicy.Uninitialized | (erase.IsChecked==true?LoginPolicy.AutoErase:0));
   }
   byte[] key=Derive(text,record);
   byte[] verifier;
   try {
    using(var mac=new HMACSHA256(key))verifier=mac.ComputeHash(Encoding.ASCII.GetBytes("PocketOS login v1"));
    if(!setup && !LoginPolicy.Matches(record,20,verifier)) {
     WrongPassword();
     return;
    }
    secret=Encoding.ASCII.GetBytes(Convert.ToBase64String(key));
   } finally {Array.Clear(key,0,key.Length);}
   if(setup) {
    verifier.CopyTo(record,20);
    CreateDisk();
    using(var file=File.OpenRead(Disk))LoginPolicy.Header(file).CopyTo(record,52);
   }
   Array.Clear(record,LoginPolicy.Failures,9);
   Save();
   if((record[LoginPolicy.Flags]&LoginPolicy.Uninitialized)!=0)ChooseBrowser();
   else page.Finish(true);
  } catch(Exception error) {
   MessageBox.Show(dialog,error.Message,"Не удалось открыть профиль",MessageBoxButton.OK,MessageBoxImage.Error);
   page.Finish(false);
  }
 }
 void WrongPassword() {
  bool eraseNow=LoginPolicy.RecordFailure(record,DateTime.UtcNow);
  Save();
  if(eraseNow) {
   LoginPolicy.RemoveProfile(Disk,State,record);
   MessageBox.Show(dialog,"Личный диск PocketOS удалён.","PocketOS");
   page.Finish(false);
   return;
  }
  message.Text="Неверный пароль.";
  UpdateDelay();
 }
 void CreateDisk() {
  string image=Path.Combine(root,"qemu","qemu-img.exe");
  string name="profile-"+Guid.NewGuid().ToString("N")+".luks";
  var info=new ProcessStartInfo(image,"create --object secret,id=profile,file="+PipePath+" -f luks -o key-secret=profile "+name+" 3G");
  info.WorkingDirectory=root;
  info.UseShellExecute=false;
  info.CreateNoWindow=true;
  Serve();
  using(var process=Process.Start(info)) {
   if(!process.WaitForExit(120000)) {process.Kill();throw new TimeoutException("Время создания диска истекло.");}
   if(process.ExitCode!=0)throw new IOException("QEMU не создал зашифрованный диск. Проверьте свободное место и поддержку LUKS.");
  }
  File.Move(Path.Combine(root,name),Disk);
 }
 // Only the random pipe name reaches the process arguments.
 void Serve() {
  var server=new NamedPipeServerStream(pipeName,PipeDirection.Out,1,PipeTransmissionMode.Byte,PipeOptions.Asynchronous);
  pipe=server;
  server.BeginWaitForConnection(result=>{
   try {
    server.EndWaitForConnection(result);
    server.Write(secret,0,secret.Length);
    server.WaitForPipeDrain();
   } catch(IOException){} catch(ObjectDisposedException){}
   finally {server.Dispose();}
  },null);
 }
 string browser;
 void ChooseBrowser() {
  ShowBrowsers(page,false,delegate(string id){browser=id;});
 }
 public static bool BrowserPage(SetupPage page,bool temporary,out string selection) {
  string selected=null;
  var panel=ShowBrowsers(page,temporary,delegate(string id){selected=id;});
  bool ok=page.Run(panel,panel);
  selection=selected;
  return ok;
 }
 static StackPanel ShowBrowsers(SetupPage page,bool temporary,Action<string> select) {
  var panel=new StackPanel { Margin=new Thickness(24) };
  panel.Children.Add(new TextBlock { Text="Какой браузер открыть?",FontSize=23 });
  panel.Children.Add(new TextBlock { Text=temporary?"Firefox работает без сети. Остальные загрузятся в память на один сеанс.":"Firefox ESR уже установлен. Для остальных нужен интернет и место на личном диске.",
   TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,8,0,16) });
  var grid=new System.Windows.Controls.Primitives.UniformGrid { Columns=4 };
  panel.Children.Add(grid);
  var hint=new TextBlock { TextWrapping=TextWrapping.Wrap,MinHeight=58,Margin=new Thickness(0,14,0,0) };
  panel.Children.Add(hint);
  var launch=new Button { IsDefault=true,Padding=new Thickness(12,9,12,9) };
  panel.Children.Add(launch);
  string[] names={"Firefox ESR","Tor Browser","Chrome","LibreWolf","Waterfox","Brave","Zen"};
  int index=0;
  foreach(string id in new[]{"firefox","tor","chrome","librewolf","waterfox","brave","zen"}) {
   string label=names[index++];
   var tile=new StackPanel();
   var icon=new System.Windows.Media.Imaging.BitmapImage();
   using(var stream=typeof(Profile).Assembly.GetManifestResourceStream("browser-"+id+".png")) {
    icon.BeginInit();
    icon.CacheOption=System.Windows.Media.Imaging.BitmapCacheOption.OnLoad;
    icon.StreamSource=stream;
    icon.EndInit();
   }
   tile.Children.Add(new Image { Source=icon,Width=48,Height=48,Margin=new Thickness(0,0,0,8) });
   tile.Children.Add(new TextBlock { Text=label,HorizontalAlignment=HorizontalAlignment.Center });
   var button=new RadioButton { Content=tile,GroupName="Browser",Margin=new Thickness(4),
    HorizontalContentAlignment=HorizontalAlignment.Center,VerticalContentAlignment=VerticalAlignment.Center,
    Padding=new Thickness(6,12,6,12) };
   button.Checked+=(sender,args)=>{
    select(id);
    launch.Content="Запустить PocketOS · "+label;
    hint.Text=id=="firefox"?"Откроется после запуска KDE. Загрузка из сети не нужна.":
     id=="tor"?"Установим Tor Browser Launcher из Flathub. При открытии он скачает Tor Browser. Ссылки по умолчанию останутся в Firefox.":
     "Установим "+label+" из Flathub и сделаем его браузером по умолчанию. Firefox останется доступен без сети.";
   };
   grid.Children.Add(button);
   if(id=="firefox")button.IsChecked=true;
  }
  launch.Click+=(sender,args)=>{page.Finish(true);};
  if(!temporary)page.Display(panel);
  launch.Focus();
  return panel;
 }
 public void Prepare(ProcessStartInfo info) {
  if(browser!=null)info.EnvironmentVariables["POCKETOS_BROWSER"]=browser;
  else info.EnvironmentVariables.Remove("POCKETOS_BROWSER");
  if(pipe!=null)pipe.Dispose();
  Serve();
  info.EnvironmentVariables["POCKETOS_PROFILE_PIPE"]=PipePath;
  info.EnvironmentVariables["POCKETOS_PROFILE_NEW"]=(record[LoginPolicy.Flags]&LoginPolicy.Uninitialized)!=0?"1":"0";
 }
 public void Ready() {
  if((record[LoginPolicy.Flags]&LoginPolicy.Uninitialized)==0)return;
  record[LoginPolicy.Flags]&=unchecked((byte)~LoginPolicy.Uninitialized);
  Save();
 }
 public void Dispose() {
  if(pipe!=null)pipe.Dispose();
  if(secret!=null)Array.Clear(secret,0,secret.Length);
  session.Dispose();
 }
}
